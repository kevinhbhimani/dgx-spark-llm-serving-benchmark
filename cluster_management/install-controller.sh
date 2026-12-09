#!/usr/bin/env bash
set -euo pipefail

exec python3 - "$(dirname -- "${BASH_SOURCE[0]}")" <<'PY'
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath


def verify(root: Path) -> bytes:
    ledger = root / "SHA256SUMS"
    if not stat.S_ISREG(ledger.lstat().st_mode):
        raise ValueError(f"{ledger} must be a regular file")
    manifest = ledger.read_bytes()
    entries: dict[str, str] = {}
    for line in manifest.decode("utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([a-zA-Z0-9_/.-]+)", line)
        if match is None:
            raise ValueError("Invalid SHA256SUMS entry")
        digest, name = match.groups()
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or str(path) != name or name in entries:
            raise ValueError(f"Invalid SHA256SUMS path {name!r}")
        entries[name] = digest
    required = {
        "cluster.py", "cluster-release.pyz", "cluster_management/controller-requirements.lock",
        "cluster_management/ansible/ansible.cfg", "controller-release.json", "install-controller.sh",
    }
    if not required <= entries.keys() or not any(name.startswith("wheels/") for name in entries):
        raise ValueError("Controller release is missing source, checksums, or wheels")
    files: set[str] = set()
    for item in root.rglob("*"):
        mode = item.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        name = item.relative_to(root).as_posix()
        if not stat.S_ISREG(mode):
            raise ValueError(f"Unsupported file in controller release: {name}")
        if name == "SHA256SUMS":
            continue
        files.add(name)
        with item.open("rb") as stream:
            if name not in entries or hashlib.file_digest(stream, "sha256").hexdigest() != entries[name]:
                raise ValueError(f"Controller checksum mismatch: {name}")
    if files != entries.keys():
        raise ValueError(f"Missing controller files: {', '.join(sorted(entries.keys() - files))}")
    return manifest


def install(source: Path) -> Path:
    if (
        sys.version_info[:2] != (3, 12) or platform.python_implementation() != "CPython"
        or platform.system() != "Linux" or platform.machine() not in {"aarch64", "arm64"}
    ):
        raise ValueError("The controller requires ARM64 Linux and CPython 3.12")
    manifest = verify(source)
    home = Path.home()
    releases = home / ".local/share/dgx-cluster/releases"
    releases.mkdir(mode=0o700, parents=True, exist_ok=True)
    bin_directory = home / ".local/bin"
    bin_directory.mkdir(parents=True, exist_ok=True)
    launcher = bin_directory / "cluster.py"
    if launcher.exists() and not launcher.is_symlink():
        raise ValueError(f"Launcher path already exists: {launcher}")
    release = Path(tempfile.mkdtemp(prefix=f"{source.name}-", dir=releases))
    activated = False
    try:
        shutil.copytree(source, release, dirs_exist_ok=True, symlinks=True)
        if verify(release) != manifest:
            raise ValueError("Controller release changed during copy")
        metadata = json.loads((release / "controller-release.json").read_text(encoding="utf-8"))
        if (
            not isinstance(metadata, dict) or type(metadata.get("schema_version")) is not int
            or metadata["schema_version"] != 1 or metadata.get("platform") != "linux/arm64"
            or metadata.get("python") != "3.12" or not isinstance(metadata.get("ansible_core"), str)
        ):
            raise ValueError("Invalid ARM64 controller release metadata")
        environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith("ANSIBLE_") and key not in {"PYTHONPATH", "PYTHONHOME"}
        }
        subprocess.run([sys.executable, "-I", "-m", "venv", str(release / ".venv")], check=True, env=environment)
        python = release / ".venv/bin/python"
        pip = [str(python), "-I", "-m", "pip", "--isolated", "--disable-pip-version-check"]
        subprocess.run([
            *pip, "install", "--no-index", "--find-links", str(release / "wheels"),
            "--require-hashes", "--requirement", str(release / "cluster_management/controller-requirements.lock"),
        ], check=True, env=environment)
        subprocess.run([*pip, "check"], check=True, env=environment)
        configuration = release / "cluster_management/ansible/ansible.cfg"
        installed = subprocess.run(
            [str(release / ".venv/bin/ansible-playbook"), "--version"], check=True,
            env=environment | {"ANSIBLE_CONFIG": str(configuration)}, text=True, capture_output=True,
        ).stdout.splitlines()
        if not installed or f'[core {metadata["ansible_core"]}]' not in installed[0]:
            raise ValueError("Installed Ansible version differs from the controller release pin")
        with tempfile.TemporaryDirectory(prefix=".dgx-cluster-launcher-", dir=bin_directory) as directory:
            candidate = Path(directory) / "cluster.py"
            candidate.symlink_to(release / "cluster.py")
            if launcher.exists() and not launcher.is_symlink():
                raise ValueError(f"Launcher path already exists: {launcher}")
            os.replace(candidate, launcher)
            activated = True
    finally:
        if not activated:
            shutil.rmtree(release)
    return launcher


try:
    print(f"Installed controller at {install(Path(sys.argv[1]).resolve())}")
except (OSError, ValueError, subprocess.SubprocessError) as error:
    print(f"Controller installation failed: {error}", file=sys.stderr)
    sys.exit(1)
PY
