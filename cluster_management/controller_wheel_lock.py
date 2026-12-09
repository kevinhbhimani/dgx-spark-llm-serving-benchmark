"""Bind the controller's pinned dependency set to the selected ARM64 wheel bytes."""

import hashlib
import re
import sys
from pathlib import Path


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def wheel_lock(versions: Path, wheelhouse: Path) -> str:
    pins = dict(line.split("==") for line in versions.read_text(encoding="utf-8").splitlines())
    wheels: dict[str, tuple[str, str]] = {}
    for wheel in wheelhouse.glob("*.whl"):
        distribution, version, *_ = wheel.stem.split("-")
        name = normalized(distribution)
        if name in wheels:
            raise ValueError(f"Multiple wheels for {name}")
        with wheel.open("rb") as content:
            digest = hashlib.file_digest(content, "sha256").hexdigest()
        wheels[name] = (version, digest)
    if wheels.keys() != pins.keys():
        raise ValueError("Downloaded wheel names differ from controller dependency pins")
    lock: list[str] = []
    for name, version in pins.items():
        wheel_version, digest = wheels[name]
        if wheel_version != version:
            raise ValueError(f"Unexpected wheel version for {name}: {wheel_version}")
        lock.append(f"{name}=={version} --hash=sha256:{digest}\n")
    return "".join(lock)


if __name__ == "__main__":
    Path(sys.argv[3]).write_text(wheel_lock(Path(sys.argv[1]), Path(sys.argv[2])), encoding="utf-8")
