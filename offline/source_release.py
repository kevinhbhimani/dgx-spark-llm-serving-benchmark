#!/usr/bin/env python3
"""Build and apply offline source releases without replacing runtime artifacts."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import Iterator


RELEASE_FILENAME = "SOURCE_RELEASE.json"
RECEIPT_FILENAME = ".offline-release.json"
HISTORY_DIRECTORY = ".offline-releases"
CACHE_DIRECTORY = ".offline-release-source"
TRANSACTION_FILENAME = ".offline-transaction.json"
BUNDLE_TRANSACTION_DIRECTORY = ".offline-bundle-update"
SOURCE_ARCHIVE = "dgx-spark-benchmark-src.tar.gz"
SOURCE_METADATA = "commit.md"
CHECKSUM_FILENAME = "SHA256SUMS"
PATCH_APPLIER = """\
#!/usr/bin/env bash
set -euo pipefail
if (( $# > 1 )) || [[ "${1:-}" == --help ]]; then
  echo "usage: $0 [installed-source-directory]"
  if (( $# > 1 )); then exit 2; fi
  exit 0
fi
patch_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source_dir="${1:-${SRC_DIR:-$HOME/dgx-spark-llm-serving-benchmark}}"
(cd "$patch_dir" && sha256sum -c SHA256SUMS)
exec python3 "$patch_dir/source_release.py" apply --source="$source_dir"
"""
BUNDLE_SOURCE_FILES = (SOURCE_ARCHIVE, SOURCE_METADATA, RELEASE_FILENAME, "source_release.py", "install_offline.sh")
COMMIT_PATTERN = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64}|unknown)")
HASH_CHUNK_BYTES = 1024 * 1024
GIT_QUERY_TIMEOUT_SECONDS = 10
ENVIRONMENT_CHECK_TIMEOUT_SECONDS = 180
DEPENDENCY_PATHS = (
    "requirements.txt", "requirements.lock", "offline/Dockerfile.ray",
    "scripts/runtime_defaults.sh", "scripts/ray-runtime-constraints.txt",
)
EXCLUDED_NAMES = frozenset((
    ".git", ".hg", ".svn", ".venv", "venv", "env", ".aws", ".ssh",
    ".gnupg", ".codex", ".cache", "__pycache__", "figs", ".netrc", ".pypirc",
    RECEIPT_FILENAME, HISTORY_DIRECTORY, TRANSACTION_FILENAME, ".offline-release.lock",
))


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def excluded_path(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return parts[:2] == ("offline", "cluster-deploys") or any(
        part in EXCLUDED_NAMES or part.startswith((".env", "results", "offline-bundle", ".offline-", ".dgx-transfer-"))
        or part.endswith(".pyc")
        for part in parts
    )


def is_packaged_path(root: Path, name: str) -> bool:
    if excluded_path(name) or name == SOURCE_METADATA or PurePosixPath(name).parts[0] in {
        "cluster.py", "cluster_management",
    }:
        return False
    path = root / name
    for candidate in (path, *path.parents):
        if candidate == root:
            break
        if not candidate.is_symlink() and candidate.is_dir() and (
            (candidate / "BUNDLE_INFO").is_file() or (candidate / "PATCH_INFO.json").is_file()
            or (candidate / "CONFIG_PATCH.json").is_file()
            or (candidate / "controller-release.json").is_file()
        ):
            return False
    return True


def safe_name(name: str) -> str:
    while name.startswith("./"):
        name = name[2:]
    path = PurePosixPath(name)
    if not name or name == "." or path.is_absolute() or ".." in path.parts or "\\" in name \
            or path.as_posix() != name or excluded_path(name):
        raise ValueError(f"unsafe or unmanaged source path: {name!r}")
    return name


def symlink_parent(root: Path, name: str) -> str | None:
    for parent in reversed(PurePosixPath(name).parents[:-1]):
        if (root / parent).is_symlink():
            return parent.as_posix()
    return None


def destination(root: Path, name: str) -> Path:
    name = safe_name(name)
    if symlink_parent(root, name) is not None:
        raise ValueError(f"source path has a symlink parent: {name}")
    return root / name


@dataclass(frozen=True)
class SourceFile:
    path: str
    kind: str
    mode: int
    content: str

    @classmethod
    def inspect(cls, root: Path, name: str) -> SourceFile:
        path = destination(root, name)
        mode = stat.S_IMODE(path.lstat().st_mode) & 0o777
        if path.is_symlink():
            target = os.readlink(path)
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
            if posixpath.isabs(target) or resolved == ".." or resolved.startswith("../"):
                raise ValueError(f"symlink escapes source tree: {name}")
            return cls(name, "symlink", mode, target)
        if not path.is_file():
            raise ValueError(f"source entry is not a regular file: {name}")
        return cls(name, "file", mode, sha256_file(path))


def inventory(root: Path) -> tuple[SourceFile, ...]:
    entries: list[SourceFile] = []
    for directory, directories, filenames in os.walk(root, followlinks=False):
        parent = Path(directory)
        for name in sorted(directories + filenames):
            path = parent / name
            relative = path.relative_to(root).as_posix()
            if not is_packaged_path(root, relative):
                if name in directories:
                    directories.remove(name)
                continue
            if path.is_symlink() or path.is_file():
                entries.append(SourceFile.inspect(root, relative))
                if name in directories:
                    directories.remove(name)
    return tuple(sorted(entries, key=lambda entry: entry.path))


def extract_source(archive_path: Path, root: Path) -> tuple[SourceFile, ...]:
    seen: set[str] = set()
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            if member.name in (".", "./"):
                continue
            name = safe_name(member.name.rstrip("/") if member.isdir() else member.name)
            if name in seen:
                raise ValueError(f"duplicate source archive path: {name}")
            seen.add(name)
            path = destination(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            if member.isdir():
                path.mkdir(exist_ok=True)
            elif member.isfile():
                contents = archive.extractfile(member)
                if contents is None:
                    raise ValueError(f"missing archive contents: {name}")
                with contents, path.open("xb") as output:
                    shutil.copyfileobj(contents, output)
                path.chmod(member.mode & 0o777)
            elif member.issym():
                path.symlink_to(member.linkname)
                SourceFile.inspect(root, name)
            else:
                raise ValueError(f"unsupported source archive entry: {name}")
    return installed_files(root)


def installed_files(root: Path) -> tuple[SourceFile, ...]:
    entries = list(inventory(root))
    if (root / SOURCE_METADATA).exists() or (root / SOURCE_METADATA).is_symlink():
        entries.append(SourceFile.inspect(root, SOURCE_METADATA))
    return tuple(sorted(entries, key=lambda entry: entry.path))


def write_archive(root: Path, entries: tuple[SourceFile, ...], output: Path) -> None:
    with tarfile.open(output, "w:gz", dereference=False) as archive:
        for entry in entries:
            path = destination(root, entry.path)
            member = tarfile.TarInfo(entry.path)
            member.mode = entry.mode
            if entry.kind == "symlink":
                member.type = tarfile.SYMTYPE
                member.linkname = entry.content
                archive.addfile(member)
            else:
                member.size = path.stat().st_size
                with path.open("rb") as contents:
                    archive.addfile(member, contents)


def write_json(path: Path, value: object) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".offline-json-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_receipt(root: Path, release: Release) -> None:
    write_json(root / RECEIPT_FILENAME, {
        **release.serialize(), "installed_utc": datetime.now(timezone.utc).isoformat(),
    })


def read_mapping(path: Path) -> dict[str, object]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"expected JSON object: {path}")
    return dict(value)


@dataclass(frozen=True)
class Release:
    files: tuple[SourceFile, ...]
    dependencies: dict[str, str]
    archive_sha256: str
    previous_source_sha256: str = ""
    previous_snapshot_sha256: str = ""
    source_commit: str = ""
    is_delta: bool = False

    @property
    def source_sha256(self) -> str:
        return hashlib.sha256(canonical_json([asdict(entry) for entry in self.files])).hexdigest()

    def serialize(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "source_sha256": self.source_sha256,
            "dependencies": self.dependencies,
            "archive_sha256": self.archive_sha256,
            "previous_source_sha256": self.previous_source_sha256,
            "previous_snapshot_sha256": self.previous_snapshot_sha256,
            "source_commit": self.source_commit,
            "is_delta": self.is_delta,
            "files": [asdict(entry) for entry in self.files],
        }

    @classmethod
    def read(cls, path: Path) -> Release:
        document = read_mapping(path)
        records = document.get("files")
        dependencies = document.get("dependencies")
        if document.get("schema_version") != 1 or not isinstance(records, list) \
                or not isinstance(dependencies, dict) \
                or any(not isinstance(key, str) or not isinstance(value, str)
                       for key, value in dependencies.items()):
            raise ValueError(f"invalid source release: {path}")
        entries: list[SourceFile] = []
        for record in records:
            if not isinstance(record, dict) or set(record) != {"path", "kind", "mode", "content"}:
                raise ValueError(f"invalid source file record: {path}")
            name, kind, mode, content = (record[key] for key in ("path", "kind", "mode", "content"))
            if not isinstance(name, str) or not isinstance(kind, str) or kind not in ("file", "symlink") \
                    or type(mode) is not int or not 0 <= mode <= 0o777 or not isinstance(content, str):
                raise ValueError(f"invalid source file fields: {path}")
            if kind == "file" and (len(content) != 64 or any(character not in "0123456789abcdef" for character in content)):
                raise ValueError(f"invalid source file digest: {name}")
            entries.append(SourceFile(safe_name(name), kind, mode, content))
        names = [entry.path for entry in entries]
        archive_hash = document.get("archive_sha256")
        previous_hash = document.get("previous_source_sha256", "")
        snapshot_hash = document.get("previous_snapshot_sha256", "")
        source_commit = document.get("source_commit", "")
        is_delta = document.get("is_delta", False)
        if names != sorted(set(names)) or not isinstance(archive_hash, str) \
                or not isinstance(previous_hash, str) or not isinstance(snapshot_hash, str) \
                or not isinstance(source_commit, str) or (source_commit and not COMMIT_PATTERN.fullmatch(source_commit)) \
                or not isinstance(is_delta, bool) or (is_delta and not previous_hash):
            raise ValueError(f"invalid source release inventory: {path}")
        for digest in (archive_hash, previous_hash, snapshot_hash, str(document.get("source_sha256"))):
            if digest and (len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest)):
                raise ValueError(f"invalid release digest: {path}")
        release = cls(tuple(entries), dict(dependencies), archive_hash, previous_hash, snapshot_hash, source_commit, is_delta)
        if document.get("source_sha256") != release.source_sha256:
            raise ValueError(f"source manifest hash mismatch: {path}")
        return release


def dependency_files(entries: tuple[SourceFile, ...]) -> dict[str, str]:
    by_path = {entry.path: entry for entry in entries}
    identities: dict[str, str] = {}
    for dependency_path in DEPENDENCY_PATHS:
        if dependency_path not in by_path:
            identities[dependency_path] = "missing"
            continue
        name = dependency_path
        visited: set[str] = set()
        chain: list[dict[str, object]] = []
        while True:
            if name in visited or name not in by_path:
                raise ValueError(f"dependency symlink is cyclic or unresolved: {dependency_path}")
            visited.add(name)
            entry = by_path[name]
            chain.append(asdict(entry))
            if entry.kind == "file":
                break
            name = safe_name(posixpath.normpath(posixpath.join(posixpath.dirname(name), entry.content)))
        identities[dependency_path] = hashlib.sha256(canonical_json(chain)).hexdigest()
    return identities


def bundle_checksums(bundle: Path) -> dict[str, str]:
    checksums: dict[str, str] = {}
    for line in (bundle / CHECKSUM_FILENAME).read_text(encoding="utf-8").splitlines():
        checksum, name = line.split(maxsplit=1)
        checksums[name.lstrip("*").removeprefix("./")] = checksum
    return checksums


def recorded_commit(root: Path) -> str:
    metadata = root / SOURCE_METADATA
    if metadata.is_file() and not metadata.is_symlink():
        for line in metadata.read_text(encoding="utf-8").splitlines():
            commit = line.removeprefix("- Commit: ")
            if commit != line and COMMIT_PATTERN.fullmatch(commit):
                return commit
    return "unknown"


def bundle_release(bundle: Path, stage: Path | None = None) -> Release:
    pending = bundle / BUNDLE_TRANSACTION_DIRECTORY
    if pending.exists() or pending.is_symlink():
        raise ValueError("interrupted bundle update; apply the same patch again")
    if stage is None:
        with tempfile.TemporaryDirectory(prefix="offline-source-") as temporary:
            return bundle_release(bundle, Path(temporary))
    checksums = bundle_checksums(bundle)
    for name in ("BUNDLE_INFO", SOURCE_ARCHIVE):
        if checksums.get(name) != sha256_file(bundle / name):
            raise ValueError(f"bundle checksum mismatch: {name}")
    entries = extract_source(bundle / SOURCE_ARCHIVE, stage)
    dependencies = dependency_files(entries)
    dependencies.update({
        "artifact:" + name: checksum for name, checksum in checksums.items()
        if name.startswith(("wheels/", "vllm-ray-image.tar.")) or name == "BUNDLE_INFO"
    })
    if not any(name.startswith("artifact:vllm-ray-image.tar.") for name in dependencies):
        raise ValueError("bundle image checksum is missing")
    release = Release(entries, dependencies, checksums[SOURCE_ARCHIVE], source_commit=recorded_commit(stage))
    if (bundle / RELEASE_FILENAME).exists():
        recorded = Release.read(bundle / RELEASE_FILENAME)
        if replace(recorded, source_commit=recorded.source_commit or release.source_commit) != release:
            raise ValueError("bundle source manifest differs from its archive")
    return release


def report_changes(before: tuple[SourceFile, ...], after: tuple[SourceFile, ...], prefix: str = "") -> None:
    old = {entry.path: entry for entry in before}
    new = {entry.path: entry for entry in after}
    for name in sorted(old.keys() | new.keys()):
        if old.get(name) != new.get(name):
            action = "add" if name not in old else "delete" if name not in new else "change"
            print(f"{prefix}{action} {name}")


def verify_tree(root: Path, release: Release) -> None:
    report_changes(release.files, installed_files(root), "local ")


def changed_files(baseline: Release, target_files: tuple[SourceFile, ...]) -> tuple[SourceFile, ...]:
    previous = {entry.path: entry for entry in baseline.files}
    return tuple(entry for entry in target_files if previous.get(entry.path) != entry)


def verify_payload(directory: Path, release: Release, stage: Path, baseline: Release | None = None) -> None:
    archive = directory / SOURCE_ARCHIVE
    if sha256_file(archive) != release.archive_sha256:
        raise ValueError("source archive checksum mismatch")
    expected = release.files
    if release.is_delta:
        if baseline is None or release.previous_source_sha256 != baseline.source_sha256:
            raise ValueError("source delta requires its baseline manifest")
        expected = changed_files(baseline, release.files)
    if extract_source(archive, stage) != expected:
        raise ValueError("source archive differs from its manifest")
    if dependency_files(release.files) != {
        name: release.dependencies.get(name) for name in DEPENDENCY_PATHS
    }:
        raise ValueError("source dependency inputs differ from the runtime bundle")
    if not release.is_delta and release.source_commit and recorded_commit(stage) != release.source_commit:
        raise ValueError("source commit differs from its manifest")


def git_source_metadata(root: Path) -> tuple[str, str]:
    if not (root / ".git").exists():
        return "unknown", "unknown"

    def query_git(*arguments: str) -> bytes | None:
        try:
            return subprocess.run(
                ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *arguments],
                cwd=root, capture_output=True, check=True, timeout=GIT_QUERY_TIMEOUT_SECONDS,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return None

    git_root = query_git("rev-parse", "--show-toplevel")
    if not git_root or Path(os.fsdecode(git_root.removesuffix(b"\n"))) != root.resolve():
        return "unknown", "unknown"
    commit_output = query_git("rev-parse", "--verify", "HEAD^{commit}")
    commit = (commit_output or b"").decode("ascii", errors="replace").strip()
    status = query_git("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")
    worktree_state = "unknown"
    if status is not None:
        worktree_state = "modified" if status else "clean"
    return commit if COMMIT_PATTERN.fullmatch(commit) else "unknown", worktree_state


def write_source_metadata(
    stage: Path, checkout_commit: str, worktree_state: str, *,
    bundled_at: str | None = None, is_scoped: bool = False,
) -> SourceFile:
    heading = "# Bundle source metadata" if bundled_at is not None else "# Source release metadata"
    release_commit = "unknown" if is_scoped else checkout_commit
    lines = [heading, "", f"- Commit: {release_commit}"]
    if bundled_at is not None:
        lines.append(f"- Source bundled at (UTC): {bundled_at}")
    if is_scoped and checkout_commit != "unknown":
        lines.append(f"- Build checkout commit: {checkout_commit}")
    lines.append(f"- Git working tree: {worktree_state}")
    (stage / SOURCE_METADATA).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return SourceFile.inspect(stage, SOURCE_METADATA)


def copy_source_file(root: Path, stage: Path, entry: SourceFile) -> None:
    target = destination(stage, entry.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if entry.kind == "symlink":
        target.symlink_to(entry.content)
    else:
        shutil.copy2(destination(root, entry.path), target)


def source_snapshot(root: Path, output: Path, metadata: Path | None = None, *, is_bundle: bool = False) -> None:
    if output.exists():
        raise ValueError(f"output path already exists: {output}")
    entries = inventory(root)
    with tempfile.TemporaryDirectory(prefix="offline-source-") as temporary:
        stage = Path(temporary)
        if metadata is not None:
            shutil.copy2(metadata, stage / SOURCE_METADATA)
        else:
            bundled_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if is_bundle else None
            write_source_metadata(stage, *git_source_metadata(root), bundled_at=bundled_at)
        for entry in entries:
            copy_source_file(root, stage, entry)
        for entry in entries:
            if SourceFile.inspect(root, entry.path) != entry:
                raise ValueError(f"source changed while its snapshot was being copied: {entry.path}")
        if any(SourceFile.inspect(stage, entry.path) != entry for entry in entries):
            raise ValueError("source changed while its snapshot was being copied")
        write_archive(stage, installed_files(stage), output)


def patch_source_entries(
    root: Path, baseline: Release, included_paths: tuple[str, ...],
) -> tuple[SourceFile, ...]:
    if not included_paths:
        return inventory(root)

    entries = {entry.path: entry for entry in baseline.files if entry.path != SOURCE_METADATA}
    for name in sorted({safe_name(path) for path in included_paths}):
        destination(root, name)
        if not is_packaged_path(root, name):
            raise ValueError(f"unmanaged source path: {name}")
        try:
            entries[name] = SourceFile.inspect(root, name)
        except (FileNotFoundError, NotADirectoryError) as error:
            if name not in entries:
                raise ValueError(f"source path is absent from the checkout and baseline: {name}") from error
            del entries[name]
    for name in entries:
        if any(parent.as_posix() in entries for parent in PurePosixPath(name).parents):
            raise ValueError(f"selected file paths conflict with the baseline: {name}")
    return tuple(sorted(entries.values(), key=lambda entry: entry.path))


def build_patch(
    root: Path, base: Path, output: Path, included_paths: tuple[str, ...] = (),
) -> None:
    if output.exists():
        raise ValueError(f"output path already exists: {output}")
    if (base / "BUNDLE_INFO").exists():
        baseline = bundle_release(base)
    else:
        baseline = Release.read(base / RELEASE_FILENAME)
        if not baseline.source_commit and not baseline.is_delta:
            with tempfile.TemporaryDirectory(prefix="offline-source-") as temporary:
                verify_payload(base, baseline, Path(temporary))
                baseline = replace(baseline, source_commit=recorded_commit(Path(temporary)))
        elif sha256_file(base / SOURCE_ARCHIVE) != baseline.archive_sha256:
            raise ValueError("baseline source archive checksum mismatch")
    source_entries = patch_source_entries(root, baseline, included_paths)
    if included_paths:
        if source_entries == tuple(entry for entry in baseline.files if entry.path != SOURCE_METADATA):
            raise ValueError("selected source files match the packaged baseline")
    output.parent.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix=".offline-build-", dir=output.parent) as temporary,
        tempfile.TemporaryDirectory(prefix=".offline-payload-") as payload_directory,
    ):
        stage = Path(temporary)
        payload = Path(payload_directory)
        metadata = write_source_metadata(payload, *git_source_metadata(root), is_scoped=bool(included_paths))
        entries = tuple(sorted((*source_entries, metadata), key=lambda entry: entry.path))
        changed_dependencies = [
            name for name, checksum in dependency_files(entries).items()
            if baseline.dependencies.get(name) != checksum
        ]
        if changed_dependencies:
            raise ValueError("runtime rebuild required for: " + ", ".join(changed_dependencies))
        changes = changed_files(baseline, entries)
        if entries == baseline.files:
            raise ValueError("source matches the packaged baseline")
        for entry in changes:
            if entry.path != SOURCE_METADATA:
                copy_source_file(root, payload, entry)
        if any(SourceFile.inspect(payload, entry.path) != entry for entry in changes) \
                or patch_source_entries(root, baseline, included_paths) != source_entries:
            raise ValueError("source changed while its patch was being built")
        write_archive(payload, changes, stage / SOURCE_ARCHIVE)
        release = Release(
            entries, baseline.dependencies, sha256_file(stage / SOURCE_ARCHIVE), baseline.source_sha256,
            source_commit=recorded_commit(payload), is_delta=True,
        )
        write_json(stage / RELEASE_FILENAME, release.serialize())
        write_json(stage / "PATCH_INFO.json", {
            "base_source_sha256": baseline.source_sha256,
            "base_commit": baseline.source_commit or "unknown",
            "target_source_sha256": release.source_sha256,
            "target_commit": release.source_commit,
            "created_utc": datetime.now(timezone.utc).isoformat(),
        })
        shutil.copy2(Path(__file__), stage / "source_release.py")
        applier = stage / "apply.sh"
        applier.write_text(PATCH_APPLIER, encoding="utf-8")
        applier.chmod(0o755)
        with (stage / CHECKSUM_FILENAME).open("w", encoding="utf-8") as checksums:
            for path in sorted(stage.iterdir()):
                if path.name != CHECKSUM_FILENAME:
                    checksums.write(f"{sha256_file(path)}  {path.name}\n")
        (stage / ".gitignore").write_text("*\n", encoding="utf-8")
        os.rename(stage, output)
    report_changes(baseline.files, entries)
    print(f"source update written to {output}")


@contextmanager
def installation_lock(root: Path) -> Iterator[None]:
    with (root / ".offline-release.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def validate_environment(root: Path, stage: Path) -> None:
    python = root / ".venv/bin/python"
    if not python.exists():
        raise ValueError("installed .venv/bin/python is missing")
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    environment.update({"PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"})
    subprocess.run(
        [str(python), str(stage / "scripts/check_environment.py")],
        cwd=stage, env=environment, check=True, timeout=ENVIRONMENT_CHECK_TIMEOUT_SECONDS,
    )


def check_update(root: Path, current: Release, target: Release, restored_release: Release | None = None) -> None:
    if (root / TRANSACTION_FILENAME).exists():
        raise ValueError("interrupted source update; run rollback before applying another update")
    if target.previous_source_sha256 != current.source_sha256:
        raise ValueError("source update requires a different installed baseline")
    runtime_release = target if restored_release is None else restored_release
    if current.dependencies != runtime_release.dependencies:
        raise ValueError("source update requires a different runtime bundle")


def complete_source(stage: Path, baseline_tree: Path, current: Release, target: Release) -> None:
    replacements = {entry.path for entry in changed_files(current, target.files)}
    for entry in target.files:
        if entry.path in replacements:
            continue
        try:
            matches = SourceFile.inspect(baseline_tree, entry.path) == entry
        except (OSError, ValueError):
            matches = False
        if not matches:
            raise ValueError(f"pristine baseline file is unavailable: {entry.path}")
        copy_source_file(baseline_tree, stage, entry)
    if installed_files(stage) != target.files or (target.source_commit and recorded_commit(stage) != target.source_commit):
        raise ValueError("reconstructed source differs from its manifest")


def source_cache_path(root: Path, release: Release) -> Path:
    return root / CACHE_DIRECTORY / f"{release.source_sha256}.tar.gz"


def cache_source(root: Path, release: Release, source: Path, *, is_archive: bool = False) -> None:
    cached = source_cache_path(root, release)
    if cached.parent.is_symlink():
        raise ValueError("source cache directory is a symlink")
    cached.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".offline-cache-", dir=cached.parent) as temporary:
        candidate = Path(temporary) / SOURCE_ARCHIVE
        if is_archive:
            shutil.copyfile(source, candidate)
            if sha256_file(candidate) != release.archive_sha256:
                raise ValueError("baseline source archive checksum mismatch")
        else:
            write_archive(source, release.files, candidate)
        os.replace(candidate, cached)


def updated_files(current: Release, target: Release, installed: tuple[SourceFile, ...]) -> tuple[SourceFile, ...]:
    old = {entry.path: entry for entry in current.files}
    new = {entry.path: entry for entry in target.files}
    changed_paths = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
    replacements = [entry for entry in target.files if entry.path in changed_paths]
    retained = [
        entry for entry in installed if entry.path not in changed_paths and not any(
            entry.path.startswith(replacement.path + "/") or replacement.path.startswith(entry.path + "/")
            for replacement in replacements
        )
    ]
    return tuple(sorted(retained + replacements, key=lambda entry: entry.path))


def activate_tree(root: Path, stage: Path, old: Release, new: Release, force: bool = False) -> None:
    old_files = {entry.path: entry for entry in old.files}
    new_paths = {entry.path for entry in new.files}
    for entry in reversed(old.files):
        if entry.path not in new_paths:
            path = destination(root, entry.path)
            if path.is_symlink() or path.is_file():
                path.unlink()
    for entry in new.files:
        if not force and old_files.get(entry.path) == entry:
            continue
        path = destination(root, entry.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir() and not path.is_symlink():
            for child in sorted(path.rglob("*"), reverse=True):
                if child.is_dir() and not child.is_symlink():
                    child.rmdir()
            path.rmdir()
        descriptor, temporary = tempfile.mkstemp(prefix=".offline-file-", dir=path.parent)
        os.close(descriptor)
        temporary_path = Path(temporary)
        try:
            if entry.kind == "symlink":
                temporary_path.unlink()
                temporary_path.symlink_to(entry.content)
            else:
                shutil.copy2(destination(stage, entry.path), temporary_path)
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)


def save_history(root: Path, release: Release) -> Path:
    entries = installed_files(root)
    snapshot_hash = hashlib.sha256(canonical_json({
        "release": release.serialize(), "files": [asdict(entry) for entry in entries],
    })).hexdigest()
    history = root / HISTORY_DIRECTORY / snapshot_hash
    if not history.exists():
        history.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".offline-save-", dir=history.parent) as temporary:
            stage = Path(temporary)
            write_archive(root, entries, stage / SOURCE_ARCHIVE)
            saved = Release(entries, {**release.dependencies, **dependency_files(entries)}, sha256_file(stage / SOURCE_ARCHIVE))
            write_json(stage / RELEASE_FILENAME, saved.serialize())
            with tempfile.TemporaryDirectory(prefix="offline-source-") as extracted:
                verify_payload(stage, saved, Path(extracted))
            receipt = root / RECEIPT_FILENAME
            write_json(stage / RECEIPT_FILENAME, read_mapping(receipt) if receipt.exists() else release.serialize())
            os.rename(stage, history)
    return history


def apply_update(root: Path, patch: Path, check_only: bool, restored_release: Release | None = None) -> None:
    current = Release.read(root / RECEIPT_FILENAME)
    target = Release.read(patch / RELEASE_FILENAME)
    check_update(root, current, target, restored_release)
    with tempfile.TemporaryDirectory(prefix="offline-source-") as temporary:
        stage = Path(temporary) / "target"
        stage.mkdir()
        verify_payload(patch, target, stage, current)
        if target.is_delta:
            cached = source_cache_path(root, current)
            if cached.exists():
                if cached.parent.is_symlink() or cached.is_symlink():
                    raise ValueError("cached source path is a symlink")
                baseline_tree = Path(temporary) / "baseline"
                baseline_tree.mkdir()
                if extract_source(cached, baseline_tree) != current.files:
                    raise ValueError("cached source differs from its manifest; register with the matching bundle")
                complete_source(stage, baseline_tree, current, target)
            else:
                try:
                    complete_source(stage, root, current, target)
                except ValueError as exc:
                    raise ValueError(f"{exc}; register with the matching bundle to cache its source") from exc
        if restored_release is None:
            validate_environment(root, stage)
        verify_tree(root, current)
        report_changes(current.files, target.files)
        if check_only:
            print(f"source update validated: {current.source_sha256} -> {target.source_sha256}")
            return
        with installation_lock(root):
            check_update(root, current, target, restored_release)
            if Release.read(root / RECEIPT_FILENAME) != current:
                raise ValueError("installed baseline changed during validation; retry the update")
            history = save_history(root, current)
            before = replace(Release.read(history / RELEASE_FILENAME), previous_snapshot_sha256=history.name)
            entries = updated_files(current, target, before.files)
            after = Release(entries, {**target.dependencies, **dependency_files(entries)}, "")
            receipt = replace(
                target if restored_release is None else restored_release,
                previous_source_sha256=current.source_sha256, previous_snapshot_sha256=history.name,
            )
            if restored_release is None:
                cache_source(root, target, stage)
            write_json(root / TRANSACTION_FILENAME, {"before": before.serialize(), "after": after.serialize()})
            try:
                activate_tree(root, stage, before, after)
                if installed_files(root) != after.files:
                    raise ValueError("installed source differs from the planned update")
                verify_tree(root, target)
                write_receipt(root, receipt)
                (root / TRANSACTION_FILENAME).unlink()
            except BaseException:
                recover_transaction(root)
                raise
    print(f"installed source SHA-256: {receipt.source_sha256}")


def stage_bundle_update(bundle: Path, patch: Path, target: Release, pending: Path, source_workspace: Path) -> bool:
    baseline_tree, target_tree = source_workspace / "baseline", source_workspace / "target"
    for directory in (baseline_tree, target_tree, pending):
        directory.mkdir()
    baseline = bundle_release(bundle, baseline_tree)
    if target.dependencies != baseline.dependencies:
        raise ValueError("source update requires a different bundle baseline")
    if target.source_sha256 == baseline.source_sha256:
        return False
    if target.previous_source_sha256 != baseline.source_sha256:
        raise ValueError("source update requires a different bundle baseline")
    verify_payload(patch, target, target_tree, baseline)
    if target.is_delta:
        complete_source(target_tree, baseline_tree, baseline, target)
    archive = pending / SOURCE_ARCHIVE
    write_archive(target_tree, target.files, archive)
    release = Release(target.files, baseline.dependencies, sha256_file(archive), source_commit=recorded_commit(target_tree))
    write_json(pending / RELEASE_FILENAME, release.serialize())
    shutil.copy2(target_tree / SOURCE_METADATA, pending / SOURCE_METADATA)
    shutil.copy2(Path(__file__), pending / "source_release.py")
    installer = target_tree / "offline/install_offline.sh"
    if installer.is_file() and not installer.is_symlink():
        shutil.copy2(installer, pending / "install_offline.sh")
    checksums = bundle_checksums(bundle)
    checksums.update({path.name: sha256_file(path) for path in pending.iterdir()})
    (pending / CHECKSUM_FILENAME).write_text(
        "".join(f"{digest}  {name}\n" for name, digest in sorted(checksums.items())), encoding="utf-8",
    )
    report_changes(baseline.files, target.files)
    return True


def publish_bundle_update(bundle: Path, pending: Path, target: Release, workspace: Path) -> None:
    if pending.is_symlink():
        raise ValueError("pending bundle update directory is a symlink")
    staged = Release.read(pending / RELEASE_FILENAME)
    if staged.files != target.files or staged.dependencies != target.dependencies or (
        target.source_commit and staged.source_commit != target.source_commit
    ):
        raise ValueError("a different bundle update is pending; apply its patch again")
    checksums = bundle_checksums(pending)
    current_checksums = bundle_checksums(bundle)
    if {name: digest for name, digest in checksums.items() if name not in BUNDLE_SOURCE_FILES} != {
        name: digest for name, digest in current_checksums.items() if name not in BUNDLE_SOURCE_FILES
    }:
        raise ValueError("pending bundle update changes runtime checksums")
    changed = tuple(name for name in BUNDLE_SOURCE_FILES if (pending / name).exists())
    if any((pending / name).is_symlink() or sha256_file(pending / name) != checksums.get(name) for name in changed) \
            or any(name not in changed for name in (SOURCE_ARCHIVE, SOURCE_METADATA, RELEASE_FILENAME, "source_release.py")):
        raise ValueError("pending bundle update checksum mismatch")
    # The staged files remain available if the process stops during publication.
    for name in (*changed, CHECKSUM_FILENAME):
        candidate = workspace / name
        shutil.copy2(pending / name, candidate)
        os.replace(candidate, bundle / name)
    os.rename(pending, workspace / "published")


def apply_bundle(bundle: Path, patch: Path) -> None:
    if bundle == Path("/"):
        raise ValueError("bundle directory cannot be /")
    target = Release.read(patch / RELEASE_FILENAME)
    if sha256_file(patch / SOURCE_ARCHIVE) != target.archive_sha256:
        raise ValueError("source archive checksum mismatch")
    pending = bundle / BUNDLE_TRANSACTION_DIRECTORY
    descriptor = os.open(bundle, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix=".offline-bundle-", dir=bundle) as temporary:
            workspace = Path(temporary)
            if not pending.exists() and not pending.is_symlink():
                with tempfile.TemporaryDirectory(prefix="offline-source-") as source_directory:
                    staged = workspace / "pending"
                    if stage_bundle_update(bundle, patch, target, staged, Path(source_directory)):
                        os.rename(staged, pending)
            if pending.exists() or pending.is_symlink():
                publish_bundle_update(bundle, pending, target, workspace)
    finally:
        os.close(descriptor)
    print(f"bundle source SHA-256: {target.source_sha256}")


def recover_transaction(root: Path) -> None:
    journal = read_mapping(root / TRANSACTION_FILENAME)
    if "cluster_transaction_version" in journal:
        raise ValueError("interrupted cluster release operation; retry install or patch from the management head")
    with tempfile.TemporaryDirectory(prefix="offline-source-") as temporary:
        stage = Path(temporary)
        for key in ("before", "after"):
            write_json(stage / (key + ".json"), journal.get(key))
        before = Release.read(stage / "before.json")
        after = Release.read(stage / "after.json")
        old = {entry.path: entry for entry in before.files}
        new = {entry.path: entry for entry in after.files}
        affected = old.keys() | new.keys()
        present: list[SourceFile] = []
        for name in affected:
            parent = symlink_parent(root, name)
            if parent is not None:
                if parent not in affected:
                    raise ValueError(f"cannot recover over a local edit: {parent}")
                continue
            path = root / name
            if path.is_dir() and not path.is_symlink() and any(
                candidate.startswith(name + "/") for candidate in affected
            ):
                continue
            if path.exists() or path.is_symlink():
                observed = SourceFile.inspect(root, name)
                if observed not in (old.get(name), new.get(name)):
                    raise ValueError(f"cannot recover over a local edit: {name}")
                present.append(observed)
        history = root / HISTORY_DIRECTORY / (before.previous_snapshot_sha256 or before.source_sha256)
        saved = Release.read(history / RELEASE_FILENAME)
        extracted = stage / "source"
        extracted.mkdir()
        verify_payload(history, saved, extracted)
        interrupted = replace(after, files=tuple(sorted(present, key=lambda entry: entry.path)))
        activate_tree(root, extracted, interrupted, before, force=True)
        recovered = {entry.path: entry for entry in installed_files(root)}
        if any(recovered.get(name) != old.get(name) for name in affected):
            raise ValueError("recovered source differs from its snapshot")
        verify_tree(root, before)
        receipt = history / RECEIPT_FILENAME
        if receipt.exists():
            write_json(root / RECEIPT_FILENAME, read_mapping(receipt))
        else:
            write_receipt(root, before)
        (root / TRANSACTION_FILENAME).unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("--source", type=Path, required=True)
    snapshot.add_argument("--output", type=Path, required=True)
    snapshot_metadata = snapshot.add_mutually_exclusive_group()
    snapshot_metadata.add_argument("--metadata", type=Path)
    snapshot_metadata.add_argument("--bundle", action="store_true", help="include the bundle timestamp")
    record = commands.add_parser("record-bundle")
    record.add_argument("--bundle", type=Path, required=True)
    register = commands.add_parser("register")
    register.add_argument("--bundle", type=Path, required=True)
    register.add_argument("--source", type=Path, required=True)
    build = commands.add_parser("build-patch")
    build.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    build.add_argument("--base", type=Path, help="installed bundle directory or previous patch directory")
    build.add_argument("output", nargs="?", type=Path, help="output directory (default: offline/source-patch)")
    build.add_argument("--include", nargs="+", default=[], metavar="FILE",
                       help="include only these source paths relative to --source")
    for name in ("check", "apply", "rollback", "verify"):
        command = commands.add_parser(name)
        if name == "apply":
            destination_arguments = command.add_mutually_exclusive_group(required=True)
            destination_arguments.add_argument("--source", type=Path)
            destination_arguments.add_argument("--bundle", type=Path)
        else:
            command.add_argument("--source", type=Path, required=True)
        if name in ("check", "apply"):
            command.add_argument("--patch", type=Path, default=Path(__file__).resolve().parent)
    arguments = parser.parse_args()
    try:
        if arguments.command == "record-bundle":
            release = bundle_release(arguments.bundle.resolve())
            write_json(arguments.bundle / RELEASE_FILENAME, release.serialize())
        elif arguments.command == "snapshot":
            source_snapshot(arguments.source.resolve(), arguments.output.resolve(), arguments.metadata,
                            is_bundle=arguments.bundle)
        elif arguments.command == "build-patch":
            source = arguments.source.resolve()
            base = arguments.base or source / "offline/offline-bundle"
            output = arguments.output or source / "offline/source-patch"
            build_patch(source, base.resolve(), output.resolve(), tuple(arguments.include))
        elif arguments.command == "apply" and arguments.bundle is not None:
            apply_bundle(arguments.bundle.resolve(strict=True), arguments.patch.resolve())
        else:
            root = arguments.source.resolve(strict=True)
            if root == Path("/"):
                raise ValueError("source directory cannot be /")
            if arguments.command == "register":
                bundle = arguments.bundle.resolve()
                release = bundle_release(bundle)
                verify_tree(root, release)
                with installation_lock(root):
                    if (root / TRANSACTION_FILENAME).exists():
                        raise ValueError("interrupted source update; run rollback before registering")
                    receipt = root / RECEIPT_FILENAME
                    current = Release.read(receipt) if receipt.exists() else None
                    if current is not None and (current.files != release.files or current.dependencies != release.dependencies):
                        raise ValueError("installation already has a different release receipt")
                    cache_source(root, release, bundle / SOURCE_ARCHIVE, is_archive=True)
                    if current is None:
                        write_receipt(root, release)
                    elif not current.source_commit:
                        write_json(receipt, {**read_mapping(receipt), "source_commit": release.source_commit})
                print(f"registered source SHA-256: {release.source_sha256}")
            elif arguments.command == "verify":
                if (root / TRANSACTION_FILENAME).exists():
                    raise ValueError("interrupted source update; run rollback before verifying")
                release = Release.read(root / RECEIPT_FILENAME)
                verify_tree(root, release)
                print(release.source_sha256)
            elif arguments.command == "rollback":
                if (root / TRANSACTION_FILENAME).exists():
                    with installation_lock(root):
                        recover_transaction(root)
                else:
                    current = Release.read(root / RECEIPT_FILENAME)
                    if not current.previous_source_sha256:
                        raise ValueError("installation has no previous source release")
                    history = root / HISTORY_DIRECTORY / (current.previous_snapshot_sha256 or current.previous_source_sha256)
                    previous = Release.read(history / RELEASE_FILENAME)
                    previous_receipt = history / RECEIPT_FILENAME
                    restored_release = Release.read(previous_receipt) if previous_receipt.exists() else previous
                    with tempfile.TemporaryDirectory(prefix="offline-source-") as temporary:
                        patch = Path(temporary)
                        shutil.copy2(history / SOURCE_ARCHIVE, patch / SOURCE_ARCHIVE)
                        target = Release(previous.files, previous.dependencies, previous.archive_sha256, current.source_sha256)
                        write_json(patch / RELEASE_FILENAME, target.serialize())
                        apply_update(root, patch, False, restored_release)
            else:
                apply_update(root, arguments.patch.resolve(), arguments.command == "check")
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"[offline-source] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
