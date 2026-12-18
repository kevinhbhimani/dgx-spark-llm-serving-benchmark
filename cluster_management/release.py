"""Validate shared artifacts and run the harness release playbook."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .ansible_runner import AnsibleRunner
from .inventory import Inventory
from .operation import Operation
from .transfer import inspect_artifact


@dataclass(frozen=True)
class Release:
    command: Literal["install", "register", "patch"]
    artifact: Path
    targets: tuple[str, ...]
    apply_batch: int
    variables: dict[str, object]
    is_config: bool = False

    def run_phase(self, runner: AnsibleRunner, *, is_check: bool) -> bool:
        batch = len(self.targets) if is_check else self.apply_batch
        return runner.run(
            "release.yml", self.variables | {"cluster_release_check": is_check, "cluster_release_batch": batch},
            expected_hosts=self.targets,
        ).ok


def prepare_release(
    root: Path, inventory: Inventory, selected: tuple[str, ...], artifact: Path, operation: Operation,
    *, requested_command: str | None = None,
) -> Release:
    shared = Path(inventory.controller.shared_root).expanduser().resolve(strict=True)
    artifact = artifact.expanduser()
    if requested_command is None and not artifact.is_absolute() and len(artifact.parts) == 1:
        artifact = shared / artifact
    artifact = artifact.resolve(strict=True)
    if artifact == shared or not artifact.is_relative_to(shared):
        raise ValueError(f"Use an artifact under shared_root ({shared})")
    backend = root / "cluster-release.pyz"
    if not backend.is_file():
        raise OSError("The controller release backend is missing. Install a complete controller release.")
    verified = inspect_artifact(artifact)
    if verified.kind == "controller":
        raise ValueError("Install controller releases with the artifact's install-controller.sh")
    command: Literal["install", "register", "patch"] = "install" if verified.kind == "bundle" else "patch"
    if requested_command == "register" and verified.kind == "bundle":
        command = "register"
    if verified.kind == "config" and requested_command is not None:
        raise ValueError("Apply config patches with deploy so the cluster inventory is updated")
    if requested_command is not None and requested_command != command:
        expected = "a full bundle" if requested_command in {"install", "register"} else "a source snapshot or legacy delta"
        raise ValueError(f"{requested_command} requires {expected}")
    operation.record.update(artifact_path=str(artifact), artifact_identity=verified.identity)
    print(f"Artifact {artifact} (SHA256SUMS {verified.identity})", flush=True)

    requests: dict[str, str] = {}
    for node_id in selected:
        node = inventory.nodes[node_id]
        payload = {
            "arguments": [
                command, "--source", node.source_dir, "--artifact", str(artifact), "--identity", verified.identity,
                "--container", node.container,
            ],
            "environment": {key: node.env[key] for key in ("HF_CACHE",) if key in node.env},
        }
        requests[node_id] = base64.b64encode(json.dumps(payload).encode()).decode("ascii")
    variables: dict[str, object] = {
        "cluster_operation_targets": list(selected),
        "cluster_release_requests": requests,
        "cluster_release_backend": base64.b64encode(str(backend).encode()).decode("ascii"),
        "cluster_release_readers": inventory.install_batch,
    }
    return Release(command, artifact, selected, inventory.install_batch if command == "install" else 1, variables,
                   verified.kind == "config")
