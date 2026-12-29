"""Check pinned model and tokenizer files on each live Ray GPU node."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys


def incomplete_snapshot_entries(snapshot: Path) -> list[str]:
    return [
        str(entry.relative_to(snapshot))
        for entry in snapshot.rglob("*")
        if entry.name.endswith(".incomplete")
        or (entry.is_symlink() and entry.resolve(strict=False).name.endswith(".incomplete"))
    ]


def validate_snapshot(repo: str, revision: str, require_weights: bool) -> None:
    from huggingface_hub import snapshot_download

    snapshot = Path(snapshot_download(
        repo,
        revision=revision or None,
        local_files_only=True,
        ignore_patterns=["original/*", "metal/*", "*.pth", "*.gguf"],
    ))
    if revision and snapshot.name != revision:
        raise RuntimeError(f"resolved snapshot is {snapshot.name}, expected {revision}")
    broken = [
        str(entry.relative_to(snapshot))
        for entry in snapshot.rglob("*")
        if entry.is_symlink() and not entry.exists()
    ]
    incomplete = incomplete_snapshot_entries(snapshot)
    missing: list[str] = []
    if require_weights:
        indexes = list(snapshot.glob("*.safetensors.index.json"))
        indexes.extend(snapshot.glob("*.bin.index.json"))
        for index in indexes:
            contents: object = json.loads(index.read_text(encoding="utf-8"))
            weight_map: object = contents.get("weight_map") if isinstance(contents, dict) else None
            if not isinstance(weight_map, dict) or not weight_map:
                raise ValueError(f"invalid weight map: {index}")
            for name in set(weight_map.values()):
                if (
                    not isinstance(name, str)
                    or not name
                    or Path(name).is_absolute()
                    or ".." in Path(name).parts
                ):
                    raise ValueError(f"invalid weight path in {index}: {name!r}")
                if not (snapshot / name).is_file():
                    missing.append(name)
        if not indexes and not (list(snapshot.glob("*.safetensors")) or list(snapshot.glob("*.bin"))):
            missing.append("no model weight files found")
    if broken or incomplete or missing:
        raise RuntimeError(
            f"{repo}@{revision or 'main'} incomplete: {len(broken)} broken link(s), "
            f"{len(incomplete)} incomplete snapshot file(s), missing={missing[:5]}"
        )


def main() -> None:
    import ray

    ray.init(address="auto", log_to_driver=False)
    expected_ips = set(os.environ["EXPECTED_RAY_IPS"].split())
    alive = {
        node["NodeManagerAddress"]: node
        for node in ray.nodes()
        if node.get("Alive")
    }
    gpu_ips = {
        ip for ip, node in alive.items()
        if node.get("Resources", {}).get("GPU", 0) > 0
    }
    if expected_ips != gpu_ips:
        raise SystemExit("[launch] Ray GPU membership changed during cache preflight")
    for ip in sorted(expected_ips):
        if ip not in alive or alive[ip].get("Resources", {}).get("GPU") != 1:
            raise SystemExit(f"[launch] CACHE PREFLIGHT FAILED: missing Ray node {ip}")
        model = os.environ["MODEL"]
        revision = os.environ["REVISION"]
        tokenizer = os.environ["TOKENIZER"]
        tokenizer_revision = os.environ["TOKENIZER_REVISION"]

        def node_check(
            selected_model: str,
            selected_revision: str,
            selected_tokenizer: str,
            selected_tokenizer_revision: str,
        ) -> str:
            validate_snapshot(selected_model, selected_revision, True)
            if selected_tokenizer and (
                selected_tokenizer,
                selected_tokenizer_revision,
            ) != (selected_model, selected_revision):
                validate_snapshot(selected_tokenizer, selected_tokenizer_revision, False)
            return "ok"

        task = ray.remote(num_cpus=0, resources={f"node:{ip}": 0.001})(node_check)
        try:
            ray.get(task.remote(model, revision, tokenizer, tokenizer_revision), timeout=120)
        except Exception as error:
            raise SystemExit(f"[launch] CACHE PREFLIGHT FAILED on {ip}: {error}") from error
        print(f"[launch]   node {ip}: pinned cache OK")


if __name__ == "__main__":
    main()
