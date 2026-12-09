"""Build a self-contained offline ARM64 controller release."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .transfer import publish_no_replace

VERSIONS = "controller-versions.txt"
WHEEL_LOCK = "controller-requirements.lock"


def run_build(arguments: list[str], root: Path) -> None:
    with subprocess.Popen(
        arguments, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    ) as process:
        if process.stdout is None:
            raise OSError("Cannot capture the build output")
        for line in process.stdout:
            print(line, end="", flush=True)
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, arguments)


def build_controller(root: Path, output: Path) -> str:
    from offline.source_release import git_source_metadata

    package = root / "cluster_management"
    output = output.expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Controller output already exists: {output}")
    if output.parent.resolve().is_relative_to(package.resolve()):
        raise ValueError("Controller output must be outside the controller source package")
    backend = root / "offline/cluster_release.py"
    if not backend.is_file():
        raise OSError("Build the controller from the development checkout")
    revision, working_tree = git_source_metadata(root)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".controller-build-", dir=output.parent) as directory:
        staging = Path(directory)
        release = staging / "release"
        shutil.copytree(package, release / package.name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copy2(root / "cluster.py", release / "cluster.py")
        shutil.copy2(package / "install-controller.sh", release / "install-controller.sh")
        run_build(
            [sys.executable, str(backend), "pack-backend", "--source", str(root), "--output",
             str(release / "cluster-release.pyz")],
            root,
        )
        wheel_export = staging / "wheelhouse"
        metadata_path = staging / "build-metadata.json"
        run_build(
            [
                "docker", "buildx", "build", "--platform", "linux/arm64",
                "--file", str(package / "Controller.Dockerfile"),
                "--output", f"type=local,dest={wheel_export}", "--metadata-file", str(metadata_path), str(package),
            ],
            root,
        )
        (wheel_export / "wheels").rename(release / "wheels")
        (wheel_export / WHEEL_LOCK).rename(release / package.name / WHEEL_LOCK)
        pins = dict(line.split("==") for line in (package / VERSIONS).read_text(encoding="utf-8").splitlines())
        metadata = {
            "schema_version": 1,
            "platform": "linux/arm64",
            "python": "3.12",
            "ansible_core": pins["ansible-core"],
            "source_revision": revision,
            "source_working_tree": working_tree,
            "built_utc": datetime.now(timezone.utc).isoformat(),
            "buildx_metadata": json.loads(metadata_path.read_text(encoding="utf-8")),
        }
        (release / "controller-release.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        ledger: list[str] = []
        for path in sorted(release.rglob("*")):
            if path.is_file():
                with path.open("rb") as stream:
                    ledger.append(f'{hashlib.file_digest(stream, "sha256").hexdigest()}  {path.relative_to(release)}\n')
        manifest = "".join(ledger).encode("utf-8")
        (release / "SHA256SUMS").write_bytes(manifest)
        publish_no_replace(release, output)
        return hashlib.sha256(manifest).hexdigest()
