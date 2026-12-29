"""Validate pinned Hugging Face snapshots and stage them in a serving cache."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile


GIBIBYTE = 1 << 30
DEFAULT_MIRROR_MARGIN_GIB = 10


def snapshot_manifest(
    hub: str, repo: str, revision: str,
) -> tuple[dict[str, int], dict[str, str]]:
    repo_root = Path(hub) / ("models--" + repo.replace("/", "--"))
    snapshot = repo_root / "snapshots" / revision
    hub_root = Path(hub).resolve()
    repo_blob_root = (repo_root / "blobs").resolve()
    shared_blob_root = (hub_root / "blobs").resolve()
    if not all(path.is_relative_to(hub_root) for path in (
        repo_root.resolve(), snapshot.resolve(), repo_blob_root, shared_blob_root,
    )):
        raise ValueError(f"snapshot or blob directory escapes {hub}")
    if not snapshot.is_dir():
        raise FileNotFoundError(f"{repo}@{revision} is missing from {hub}")

    files: dict[str, int] = {}
    links: dict[str, str] = {}
    for root, directories, names in os.walk(snapshot):
        if any((Path(root) / name).is_symlink() for name in directories):
            raise ValueError(f"directory symlink in pinned snapshot under {root}")
        for name in names:
            path = Path(root) / name
            relative_path = str(path.relative_to(hub))
            if name.endswith((".incomplete", ".lock")) or "\n" in relative_path:
                raise ValueError(f"invalid cache file in pinned snapshot: {path}")
            if path.is_symlink():
                target = os.readlink(path)
                if os.path.isabs(target):
                    raise RuntimeError(f"broken or unsafe snapshot link: {path} -> {target}")
                links[relative_path] = target
                blob = Path(os.path.normpath(path.parent / target))
                if blob.is_symlink():
                    blob_target = os.readlink(blob)
                    if (not blob.is_relative_to(repo_root)
                            or "\n" in str(blob) or os.path.isabs(blob_target)):
                        raise ValueError(f"unsafe repo blob symlink: {blob}")
                    links[str(blob.relative_to(hub))] = blob_target
                resolved_blob = blob.resolve()
                is_cache_blob = (
                    resolved_blob.is_relative_to(repo_blob_root)
                    or resolved_blob.is_relative_to(shared_blob_root)
                )
                if not is_cache_blob or not resolved_blob.is_file():
                    raise RuntimeError(f"broken or unsafe snapshot link: {path} -> {target}")
                if resolved_blob.name.endswith(".incomplete"):
                    raise RuntimeError(f"pinned snapshot references an incomplete cache file: {path} -> {target}")
                files[str(resolved_blob.relative_to(hub_root))] = resolved_blob.stat().st_size
            elif path.is_file():
                files[relative_path] = path.stat().st_size
            else:
                raise ValueError(f"unsupported cache entry: {path}")
    if not files and not links:
        raise ValueError(f"pinned snapshot is empty: {repo}@{revision}")
    return files, links


def missing_cache_entries(hub: str, files: dict[str, int], links: dict[str, str]) -> list[str]:
    missing: list[str] = []
    for relative_path, size in files.items():
        path = Path(hub) / relative_path
        if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
            missing.append(relative_path)
    for relative_path, target in links.items():
        path = Path(hub) / relative_path
        if not path.is_symlink() or os.readlink(path) != target:
            missing.append(relative_path)
    return sorted(missing)


def discard_cached_pages(path: Path, *, flush: bool) -> None:
    with path.open("rb") as source:
        if flush:
            os.fsync(source.fileno())
        try:
            os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def stage_snapshot(archive: str, cache: str, repo: str, revision: str) -> None:
    files, links = snapshot_manifest(archive, repo, revision)
    cache_root = Path(cache).resolve()
    parents = {(cache_root / relative_path).parent for relative_path in files.keys() | links.keys()}
    if any(not parent.resolve().is_relative_to(cache_root) for parent in parents):
        raise ValueError(f"snapshot destination escapes {cache_root}")
    missing = missing_cache_entries(cache, files, links)
    if not missing:
        return

    reserve_gib = int(os.environ.get("MIRROR_MARGIN_GB", str(DEFAULT_MIRROR_MARGIN_GIB)))
    if reserve_gib < 0:
        raise ValueError("MIRROR_MARGIN_GB must be non-negative")
    required_bytes = sum(files.get(relative_path, 0) for relative_path in missing)
    free_bytes = shutil.disk_usage(cache_root).free
    if free_bytes < required_bytes + reserve_gib * GIBIBYTE:
        raise OSError(
            f"{cache_root} has {free_bytes / GIBIBYTE:.1f} GiB free, needs "
            f"{required_bytes / GIBIBYTE:.1f} GiB plus {reserve_gib} GiB reserve"
        )
    print(f"[predownload] staging {repo}@{revision} from archive into {cache_root}", flush=True)
    # An interrupted transfer can leave a partial file outside the snapshot.
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=cache_root) as directory:
        temporary = Path(directory) / "entry"
        for relative_path in sorted(missing, key=links.__contains__):
            destination = cache_root / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            if relative_path in links:
                temporary.symlink_to(links[relative_path])
            else:
                source = Path(archive) / relative_path
                shutil.copyfile(source, temporary)
                discard_cached_pages(temporary, flush=True)
                discard_cached_pages(source, flush=False)
            temporary.replace(destination)


def validate_snapshot(hub: str, repo: str, revision: str, kind: str) -> Path:
    from huggingface_hub import snapshot_download

    path = Path(snapshot_download(repo, revision=revision, cache_dir=hub, local_files_only=True))
    if path.name != revision:
        raise ValueError(f"resolved snapshot is {path.name}, expected {revision}")
    broken = [str(entry.relative_to(path)) for entry in path.rglob("*")
              if entry.is_symlink() and not entry.exists()]
    partial = [
        str(entry.relative_to(path))
        for entry in path.rglob("*")
        if entry.name.endswith(".incomplete")
        or (entry.is_symlink() and entry.resolve(strict=False).name.endswith(".incomplete"))
    ]
    missing: list[str] = []
    if kind == "model":
        indexes = list(path.glob("*.safetensors.index.json")) + list(path.glob("*.bin.index.json"))
        for index in indexes:
            contents: object = json.loads(index.read_text(encoding="utf-8"))
            weight_map: object = contents.get("weight_map") if isinstance(contents, dict) else None
            if not isinstance(weight_map, dict) or not weight_map:
                raise ValueError(f"invalid weight map: {index}")
            required_weights: set[str] = set()
            for name in weight_map.values():
                if not isinstance(name, str) or not name or Path(name).is_absolute() or ".." in Path(name).parts:
                    raise ValueError(f"invalid weight path in {index}: {name!r}")
                required_weights.add(name)
            missing.extend(name for name in sorted(required_weights) if not (path / name).is_file())
        if not indexes and not (list(path.glob("*.safetensors")) or list(path.glob("*.bin"))):
            missing.append("no model weight files found")
    problems: list[str] = []
    if broken:
        problems.append("broken links: " + ", ".join(broken[:3]))
    if partial:
        problems.append(f"{len(partial)} incomplete snapshot file(s): {', '.join(partial[:3])}")
    if missing:
        problems.append("missing weights: " + ", ".join(missing[:3]))
    if problems:
        raise ValueError("; ".join(problems))
    return path


def main(arguments: list[str]) -> int:
    source, serving_cache, *specs = arguments
    errors: list[str] = []
    for repo, revision, kind in zip(specs[::3], specs[1::3], specs[2::3], strict=True):
        try:
            path = validate_snapshot(source, repo, revision, kind)
            if serving_cache:
                stage_snapshot(source, serving_cache, repo, revision)
                path = validate_snapshot(serving_cache, repo, revision, kind)
            print(f"[predownload] OK {repo}@{revision} -> {path}")
        except Exception as exc:
            errors.append(f"{repo}@{revision}: {type(exc).__name__}: {exc}")
    if errors:
        print("[predownload] CACHE PREFLIGHT FAILED:", file=sys.stderr)
        for error in errors:
            print("  " + error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
