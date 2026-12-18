#!/usr/bin/env python3
"""Build and activate verified offline cluster releases."""
from __future__ import annotations

import argparse
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import Literal
import zipfile
import zipapp

try:
    from . import source_release as source
except ImportError:
    import source_release as source


PATCH_INFO = "PATCH_INFO.json"
CONFIG_PATCH_INFO = "CONFIG_PATCH.json"
CLUSTER_INVENTORY = "cluster.toml"
BUNDLE_INFO = "BUNDLE_INFO"
IMAGE_FINGERPRINT = "IMAGE_FINGERPRINT"
RUNTIME_ENV = ".offline-runtime.env"
CLIENT_MANIFEST = ".offline-client-environment.json"
INSTALL_STATE = ".offline-install"
LOCK_NAME = "requirements.lock"
ENVIRONMENT_LINK = ".venv"
RECEIPT_FIELDS = (source.RECEIPT_FILENAME, RUNTIME_ENV, CLIENT_MANIFEST)
IMAGE_INPUTS = ("offline/Dockerfile.ray", "scripts/ray-runtime-constraints.txt", "scripts/runtime_defaults.sh")
PLATFORMS = {"linux/arm64": ("aarch64", "arm64"), "linux/amd64": ("x86_64", "amd64")}
SHA256 = re.compile(r"[0-9a-f]{64}")
DOCKER_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PYTHON_VERSION = re.compile(r"3\.[0-9]+")
RAY_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
IMAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*")
DEFAULT_CONTAINER = "vllm-spark"
IMAGE_ARCHIVES = {"vllm-ray-image.tar.gz", "vllm-ray-image.tar.zst"}
OPTIONAL_ENVIRONMENT_DISTRIBUTIONS = {"pip", "setuptools", "wheel"}
PYTHON_COMMAND_TIMEOUT = 180
DOCKER_INSPECT_TIMEOUT = 30
TransactionCommand = Literal["install", "patch", "register"]


def support_directory() -> Path:
    return Path(__file__).resolve().parent.parent / "scripts"


if Path(__file__).parent.is_dir():
    sys.path.append(str(support_directory()))

from contracts.dependency_lock import normalize_distribution_name, parse_lock
from ray_image_fingerprint import runtime_fingerprint
from resource_manager import check_local


def digest(value: object, label: str, *, optional: bool = False, docker: bool = False) -> str:
    pattern = DOCKER_DIGEST if docker else SHA256
    if not isinstance(value, str) or not (pattern.fullmatch(value) or (optional and value == "")):
        raise ValueError(f"invalid {label} digest")
    return value


def path_exists(path: Path) -> bool:
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def regular_path(path: Path) -> Path:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"expected a regular release file: {path}")
    return path


def existing_parent(path: Path) -> Path:
    while not path_exists(path):
        path = path.parent
    if not path.is_dir():
        raise ValueError(f"expected a directory at {path}")
    return path


def checked_ledger(directory: Path, identity: str | None = None) -> tuple[str, dict[str, str]]:
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError(f"shared artifact is not a directory: {directory}")
    if path_exists(directory / source.BUNDLE_TRANSACTION_DIRECTORY):
        raise ValueError(f"artifact has an interrupted bundle update: {directory}")
    ledger = regular_path(directory / source.CHECKSUM_FILENAME)
    contents = ledger.read_bytes()
    actual_identity = hashlib.sha256(contents).hexdigest()
    if identity is not None and actual_identity != digest(identity, "expected artifact"):
        raise ValueError(f"shared artifact manifest identity differs at {directory}")
    checksums: dict[str, str] = {}
    for line in contents.decode().splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if match is None:
            raise ValueError(f"invalid checksum record in {ledger}")
        expected, name = match.groups()
        name = name.removeprefix("./")
        path = PurePosixPath(name)
        if path.is_absolute() or path.as_posix() != name or name in {".", source.CHECKSUM_FILENAME} \
                or ".." in path.parts or any(character in name for character in "\\\0\r\n") \
                or name in checksums or source.symlink_parent(directory, name) is not None:
            raise ValueError(f"invalid or repeated checksum path: {name!r}")
        if source.sha256_file(regular_path(directory / name)) != expected:
            raise ValueError(f"artifact checksum mismatch: {name}")
        checksums[name] = expected
    if not checksums:
        raise ValueError(f"artifact checksum ledger is empty: {directory}")
    return actual_identity, checksums


def write_ledger(directory: Path) -> None:
    with (directory / source.CHECKSUM_FILENAME).open("x", encoding="utf-8") as ledger:
        for path in sorted(directory.rglob("*")):
            if path.is_file() and path != directory / source.CHECKSUM_FILENAME:
                ledger.write(f"{source.sha256_file(path)}  {path.relative_to(directory).as_posix()}\n")


@dataclass(frozen=True)
class Runtime:
    schema_version: int
    platform: str
    image_config_digest: str
    image_manifest_digest: str
    image_fingerprint: str
    ray_version: str
    image_inputs: dict[str, str]
    python_implementation: str
    python_version: str
    client_lock_sha256: str
    wheelhouse: dict[str, str]
    model_archive_sha256: str

    @classmethod
    def parse(cls, value: object) -> Runtime:
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__) \
                or type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("invalid runtime identity schema")
        machine = value["platform"]
        ray = value["ray_version"]
        python = value["python_version"]
        inputs = value["image_inputs"]
        wheels = value["wheelhouse"]
        if not isinstance(machine, str) or machine not in PLATFORMS \
                or not isinstance(ray, str) or not RAY_VERSION.fullmatch(ray) \
                or not isinstance(python, str) or not PYTHON_VERSION.fullmatch(python) \
                or value["python_implementation"] != "CPython" \
                or not isinstance(inputs, dict) or set(inputs) != set(IMAGE_INPUTS) \
                or not isinstance(wheels, dict) or not wheels \
                or any(not isinstance(name, str) or not is_wheel_path(name) for name in wheels):
            raise ValueError("invalid runtime image, Ray, Python, or wheelhouse identity")
        config = digest(value["image_config_digest"], "image config", optional=True, docker=True)
        manifest = digest(value["image_manifest_digest"], "image manifest", optional=True, docker=True)
        fingerprint = digest(value["image_fingerprint"], "image fingerprint", optional=True, docker=True)
        if not config and (manifest or fingerprint):
            raise ValueError("runtime image identity lacks its image config digest")
        return cls(1, machine, config, manifest, fingerprint, ray,
                   {name: digest(inputs[name], f"image input {name}") for name in IMAGE_INPUTS},
                   "CPython", python, digest(value["client_lock_sha256"], "client lock"),
                   {name: digest(checksum, name) for name, checksum in wheels.items()},
                   digest(value["model_archive_sha256"], "model archive", optional=True))

    def differences(self, other: Runtime) -> list[str]:
        preferred_identity = "image_fingerprint" if self.image_fingerprint and other.image_fingerprint \
            else "image_config_digest"
        fields = ("platform", preferred_identity, "ray_version", "image_inputs",
                  "python_implementation", "python_version", "client_lock_sha256")
        return [field for field in fields if getattr(self, field) != getattr(other, field)]


def is_wheel_path(name: str) -> bool:
    return re.fullmatch(r"wheels/[A-Za-z0-9_.+-]+\.whl", name) is not None


def wheel_hashes(checksums: dict[str, str]) -> dict[str, str]:
    wheels = {name: checksum for name, checksum in checksums.items() if name.startswith("wheels/")}
    if not wheels or any(not is_wheel_path(name) for name in wheels):
        raise ValueError("artifact wheelhouse is missing or contains invalid wheel paths")
    return wheels


def wheel_pin(name: str, runtime: Runtime) -> tuple[str, str]:
    fields = PurePosixPath(name).name.removesuffix(".whl").split("-")
    if len(fields) not in {5, 6}:
        raise ValueError(f"invalid wheel name: {name}")
    distribution, version = fields[:2]
    python, abi, system = fields[-3:]
    target_version = int(runtime.python_version.replace(".", ""))
    supports_python = False
    for tag in python.split("."):
        if tag in {"py3", f"py{target_version}", f"cp{target_version}"}:
            supports_python = True
        elif abi == "abi3" and re.fullmatch(r"cp3[0-9]+", tag) and int(tag[2:]) <= target_version:
            supports_python = True
    architecture, _ = PLATFORMS[runtime.platform]
    if not supports_python or not set(abi.split(".")) & {"abi3", "none", f"cp{target_version}"} \
            or not any(tag == "any" or tag.endswith("_" + architecture)
                       for tag in system.split(".")):
        raise ValueError(f"wheel is incompatible with {runtime.platform} CPython {runtime.python_version}: {name}")
    return normalize_distribution_name(distribution), version


def validated_lock(lock: Path, runtime: Runtime) -> dict[str, str]:
    if source.sha256_file(lock) != runtime.client_lock_sha256:
        raise ValueError("client requirements.lock differs from the declared runtime")
    pins = {pin.normalized_name: pin.version for pin in parse_lock(lock)}
    wheels = {wheel_pin(name, runtime) for name in runtime.wheelhouse}
    if missing := sorted(pins.items() - wheels):
        raise ValueError("client wheelhouse lacks locked wheels: " +
                         ", ".join(f"{name}=={version}" for name, version in missing))
    if extra := sorted(wheels - pins.items()):
        raise ValueError("client wheelhouse contains wheels outside the lock: " +
                         ", ".join(f"{name}=={version}" for name, version in extra))
    return pins


def validate_image_inputs(stage: Path, runtime: Runtime) -> None:
    for name, checksum in runtime.image_inputs.items():
        if source.sha256_file(stage / name) != checksum:
            raise ValueError(f"image build input changed: {name}; build a full bundle")
    if f"ray=={runtime.ray_version}" not in (stage / IMAGE_INPUTS[1]).read_text().splitlines():
        raise ValueError("packaged Ray pin differs from runtime Ray version")


def validate_runtime_source(stage: Path, runtime: Runtime) -> None:
    validate_image_inputs(stage, runtime)
    validated_lock(stage / LOCK_NAME, runtime)


@dataclass(frozen=True)
class Artifact:
    directory: Path
    identity: str
    source: source.Release
    kind: Literal["bundle", "snapshot", "delta", "config"]
    required: Runtime | None
    runtime: Runtime | None
    has_client_update: bool = False
    image_archive: str = ""
    image_name: str = ""
    model_archive: str = ""


def bundle_metadata(directory: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    supported = {"bundle_format", "derived_image", "derived_config_digest", "derived_manifest_digest",
                 "base_image", "base_image_id", "ray_version", "target_platform", "target_arch",
                 "target_python", "requirements_file", "requirements_sha256", "image_archive",
                 "source_archive", "model_cache_archive", "built_utc"}
    for line in (directory / BUNDLE_INFO).read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition("=")
        if not separator or name not in supported or name in fields:
            raise ValueError(f"invalid bundle metadata field: {name!r}")
        fields[name] = value
    return fields


def read_bundle(directory: Path, stage: Path, identity: str, checksums: dict[str, str]) -> Artifact:
    fields = bundle_metadata(directory)
    image = fields.get("image_archive", "")
    model = fields.get("model_cache_archive", "")
    target_platform = fields.get("target_platform", "")
    name = fields.get("derived_image", "")
    if fields.get("bundle_format") != "2" or target_platform not in PLATFORMS \
            or fields.get("target_arch") != PLATFORMS[target_platform][0] \
            or fields.get("requirements_file") != LOCK_NAME \
            or fields.get("source_archive") != source.SOURCE_ARCHIVE \
            or image not in IMAGE_ARCHIVES or model not in {"none", "model-cache.tar"} \
            or not IMAGE_NAME.fullmatch(name):
        raise ValueError(f"invalid full bundle metadata: {directory}")
    required = {BUNDLE_INFO, source.SOURCE_ARCHIVE, image}
    if model != "none":
        required.add(model)
    for optional in (IMAGE_FINGERPRINT, source.RELEASE_FILENAME):
        if path_exists(directory / optional):
            required.add(optional)
    if missing := required - checksums.keys():
        raise ValueError(f"bundle checksum ledger is missing: {', '.join(sorted(missing))}")
    release = source.bundle_release(directory, stage)
    runtime = Runtime.parse({
        "schema_version": 1, "platform": target_platform, "ray_version": fields.get("ray_version"),
        "image_config_digest": fields.get("derived_config_digest", ""),
        "image_manifest_digest": fields.get("derived_manifest_digest", ""),
        "image_fingerprint": (directory / IMAGE_FINGERPRINT).read_text().strip() if IMAGE_FINGERPRINT in checksums else "",
        "image_inputs": {name: source.sha256_file(stage / name) for name in IMAGE_INPUTS},
        "python_implementation": "CPython", "python_version": fields.get("target_python"),
        "client_lock_sha256": fields.get("requirements_sha256"), "wheelhouse": wheel_hashes(checksums),
        "model_archive_sha256": checksums[model] if model != "none" else "",
    })
    validate_runtime_source(stage, runtime)
    artifact = Artifact(directory, identity, release, "bundle", None, runtime, True, image, name,
                        model if model != "none" else "")
    return replace(artifact, runtime=legacy_image_identity(artifact, runtime))


def read_artifact(directory: Path, stage: Path, expected_identity: str | None = None) -> Artifact:
    identity, checksums = checked_ledger(directory, expected_identity)
    if BUNDLE_INFO in checksums:
        return read_bundle(directory, stage, identity, checksums)
    if CONFIG_PATCH_INFO in checksums:
        if set(checksums) != {CONFIG_PATCH_INFO, CLUSTER_INVENTORY, source.RELEASE_FILENAME, source.SOURCE_ARCHIVE}:
            raise ValueError("invalid config patch payload")
        release = source.Release.read(directory / source.RELEASE_FILENAME)
        metadata = source.read_mapping(directory / CONFIG_PATCH_INFO)
        if metadata != {"schema_version": 1, "source_sha256": release.source_sha256} or release.is_delta \
                or any(not is_config_file(entry) for entry in release.files) \
                or checksums[source.SOURCE_ARCHIVE] != release.archive_sha256 \
                or source.extract_source(directory / source.SOURCE_ARCHIVE, stage) != release.files:
            raise ValueError("invalid config patch manifest or archive")
        return Artifact(directory, identity, release, "config", None, None)
    if not {PATCH_INFO, source.RELEASE_FILENAME, source.SOURCE_ARCHIVE} <= checksums.keys():
        raise ValueError(f"artifact is missing its source release manifest or archive: {directory}")
    release = source.Release.read(directory / source.RELEASE_FILENAME)
    metadata = source.read_mapping(directory / PATCH_INFO)
    if release.is_delta and "kind" not in metadata:
        return Artifact(directory, identity, release, "delta", None, None)
    if release.is_delta or metadata.get("schema_version") != 2 or metadata.get("kind") != "source-snapshot" \
            or metadata.get("target_source_sha256") != release.source_sha256:
        raise ValueError("invalid source snapshot update manifest")
    digest(metadata.get("reference_artifact_sha256"), "snapshot reference")
    required = Runtime.parse(metadata.get("required_runtime"))
    resulting = Runtime.parse(metadata.get("resulting_runtime"))
    if replace(resulting, client_lock_sha256=required.client_lock_sha256, wheelhouse=required.wheelhouse) != required:
        raise ValueError("source snapshot changes the image, Ray pin, Python ABI, or model archive; build a full bundle")
    includes_wheels = any(name.startswith("wheels/") for name in checksums)
    if includes_wheels:
        if wheel_hashes(checksums) != resulting.wheelhouse or checksums.get(LOCK_NAME) != resulting.client_lock_sha256:
            raise ValueError("replacement client lock or wheelhouse differs from the resulting runtime")
    elif required != resulting or LOCK_NAME in checksums:
        raise ValueError("source-only snapshot changes the client runtime without a wheelhouse")
    source.verify_payload(directory, release, stage)
    validate_runtime_source(stage, resulting)
    return Artifact(directory, identity, release, "snapshot", required, resulting, includes_wheels)


def offline_environment() -> dict[str, str]:
    return {
        **{name: value for name, value in os.environ.items()
           if not name.startswith(("PIP_", "PYTHON"))},
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_NO_INDEX": "1", "PIP_CONFIG_FILE": os.devnull,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1",
    }


def collect_wheels(lock: Path, directory: Path, runtime: Runtime) -> None:
    if runtime.platform != "linux/arm64":
        raise ValueError("client dependency snapshot builds require an ARM64 bundle reference")
    directory.mkdir()
    platforms = ("manylinux_2_28_aarch64", "manylinux_2_17_aarch64", "manylinux2014_aarch64", "linux_aarch64")
    abis = (f"cp{runtime.python_version.replace('.', '')}", "abi3", "none")
    subprocess.run(
        [sys.executable, "-m", "pip", "--disable-pip-version-check", "download",
         "--requirement", str(lock), "--dest", str(directory), "--only-binary=:all:",
         "--python-version", runtime.python_version, "--implementation", "cp",
         *[argument for tag in platforms for argument in ("--platform", tag)],
         *[argument for abi in abis for argument in ("--abi", abi)]],
        check=True,
    )


def build_patch(checkout: Path, reference: Path, output: Path, include_client_dependencies: bool,
                inventory: Path | None = None) -> None:
    if path_exists(output):
        raise ValueError(f"output path already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(prefix="cluster-reference-") as reference_stage,
          tempfile.TemporaryDirectory(prefix=".offline-patch-", dir=output.parent) as output_stage,
          tempfile.TemporaryDirectory(prefix="cluster-snapshot-") as source_stage):
        if reference.is_file():
            receipt = source.read_mapping(reference)
            base = Artifact(reference, digest(receipt.get("cluster_artifact_sha256"), "reference artifact"),
                            source.Release.read(reference), "snapshot", None,
                            Runtime.parse(receipt.get("cluster_runtime")))
        else:
            base = read_artifact(reference, Path(reference_stage))
        if base.runtime is None:
            raise ValueError("use a full bundle or a source snapshot update as the reference")
        folder = Path(output_stage)
        stage = Path(source_stage)
        archive = folder / source.SOURCE_ARCHIVE
        source.source_snapshot(checkout, archive)
        entries = source.extract_source(archive, stage)
        resulting = base.runtime
        validate_image_inputs(stage, resulting)
        if include_client_dependencies:
            lock = folder / LOCK_NAME
            shutil.copyfile(stage / LOCK_NAME, lock)
            parse_lock(lock)
            collect_wheels(lock, folder / "wheels", resulting)
            wheels = {path.relative_to(folder).as_posix(): source.sha256_file(path)
                      for path in (folder / "wheels").iterdir()}
            resulting = replace(resulting, client_lock_sha256=source.sha256_file(lock), wheelhouse=wheels)
        elif source.sha256_file(stage / LOCK_NAME) != resulting.client_lock_sha256:
            raise ValueError("client requirements.lock changed; specify --include-client-deps")
        validate_runtime_source(stage, resulting)
        dependencies = {**source.dependency_files(entries), **{
            key: value for key, value in base.source.dependencies.items()
            if key.startswith("artifact:") and not key.startswith("artifact:wheels/")
        }, **{f"artifact:{name}": value for name, value in resulting.wheelhouse.items()}}
        release = source.Release(entries, dependencies, source.sha256_file(archive),
                                 source_commit=source.recorded_commit(stage))
        source.write_json(folder / source.RELEASE_FILENAME, release.serialize())
        source.write_json(folder / PATCH_INFO, {
            "schema_version": 2, "kind": "source-snapshot", "required_runtime": asdict(base.runtime),
            "resulting_runtime": asdict(resulting), "target_source_sha256": release.source_sha256,
            "reference_artifact_sha256": base.identity, "created_utc": datetime.now(timezone.utc).isoformat(),
        })
        if inventory is not None:
            shutil.copyfile(inventory, folder / CLUSTER_INVENTORY)
        write_ledger(folder)
        if path_exists(output):
            raise ValueError(f"output path already exists: {output}")
        os.rename(folder, output)
    print(f"source snapshot {release.source_sha256} written to {output}")


def is_config_file(entry: source.SourceFile) -> bool:
    return entry.path.startswith("configs/") and entry.kind == "file"


def build_config_patch(checkout: Path, inventory: Path, output: Path) -> None:
    if path_exists(output):
        raise ValueError(f"output path already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(prefix=".offline-config-", dir=output.parent) as temporary,
          tempfile.TemporaryDirectory(prefix="cluster-config-") as verification):
        folder = Path(temporary)
        config_root = checkout / "configs"
        if not config_root.is_dir() or config_root.is_symlink():
            raise ValueError("config patch requires a regular configs/ directory")
        entries = tuple(replace(entry, path=f"configs/{entry.path}") for entry in source.inventory(config_root))
        if not entries or any(not is_config_file(entry) for entry in entries):
            raise ValueError("config patch requires a nonempty configs/ tree of regular files")
        archive = folder / source.SOURCE_ARCHIVE
        source.write_archive(checkout, entries, archive)
        if source.extract_source(archive, Path(verification)) != entries:
            raise ValueError("configuration changed while building the patch")
        release = source.Release(entries, {}, source.sha256_file(archive))
        shutil.copyfile(inventory, folder / CLUSTER_INVENTORY)
        source.write_json(folder / source.RELEASE_FILENAME, release.serialize())
        source.write_json(folder / CONFIG_PATCH_INFO, {"schema_version": 1, "source_sha256": release.source_sha256})
        write_ledger(folder)
        if path_exists(output):
            raise ValueError(f"output path already exists: {output}")
        os.rename(folder, output)
    print(f"config patch {release.source_sha256} written to {output}")


def pack_backend(checkout: Path, output: Path) -> None:
    if path_exists(output):
        raise ValueError(f"output path already exists: {output}")
    with tempfile.TemporaryDirectory(prefix="cluster-backend-") as temporary:
        stage = Path(temporary)
        for name in ("offline/cluster_release.py", "offline/source_release.py",
                     "scripts/ray_image_fingerprint.py", "scripts/resource_manager.py",
                     "offline/image_archive_platform.py", "scripts/contracts/dependency_lock.py"):
            origin = checkout / name
            destination = stage / ("contracts" if origin.parent.name == "contracts" else "") / origin.name
            destination.parent.mkdir(exist_ok=True)
            shutil.copyfile(origin, destination)
        zipapp.create_archive(stage, target=output, main="cluster_release:entrypoint", compressed=True)


def docker_output(arguments: Sequence[str]) -> str:
    completed = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=DOCKER_INSPECT_TIMEOUT)
    if completed.returncode:
        raise ValueError(f"Docker {arguments[0]} failed: {completed.stderr.strip() or completed.stdout.strip()}")
    return completed.stdout


def check_idle(container: str) -> None:
    if check_local("all"):
        raise ValueError("local benchmark or cache resources are busy or unavailable")
    containers = docker_output(["ps", "--no-trunc", "--format", "{{.Names}}\t{{.Command}}"])
    for line in containers.splitlines():
        name, _, command = line.partition("\t")
        if name in {container, f"{container}-solo", DEFAULT_CONTAINER, f"{DEFAULT_CONTAINER}-solo"} or "ray start" in command:
            raise ValueError(f"container {name} is running; stop workloads and Ray before applying the release")


def configured_lock(root: Path, stage: Path) -> Path:
    environment = os.environ.copy()
    environment.pop("DGX_SPARK_ENV_LOADED", None)
    environment.setdefault("ENV_FILE", str(root / ".env"))
    script = root / "scripts/connectx_env.sh"
    if not script.is_file():
        script = stage / "scripts/connectx_env.sh"
    result = subprocess.run(
        ["bash", "-c", 'source "$1" >&2 && printf "%s\\0" "$CAMPAIGN_LOCK_FILE"', "cluster-lock", str(script)],
        cwd=existing_parent(root), env=environment, stdout=subprocess.PIPE,
        check=True, timeout=DOCKER_INSPECT_TIMEOUT,
    )
    lock = Path(os.fsdecode(result.stdout.removesuffix(b"\0")))
    if not lock.is_absolute() or b"\n" in result.stdout or not result.stdout.endswith(b"\0"):
        raise ValueError("the harness's resource lock must resolve to an absolute file path")
    return lock


@contextmanager
def resource_lock(path: Path, check_only: bool) -> Iterator[None]:
    if not check_only:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o444)
            os.close(descriptor)
        except FileExistsError:
            pass
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        if not check_only:
            raise
        yield
        return
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"benchmark resource lock is not a regular file: {path}")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"benchmark resource lock is busy: {path}") from exc
        yield
    finally:
        os.close(descriptor)


def verify_python(runtime: Runtime) -> None:
    host_arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(platform.machine(), platform.machine())
    expected_arch = PLATFORMS[runtime.platform][0]
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    if host_arch != expected_arch:
        raise ValueError(f"artifact targets {expected_arch}, host is {host_arch}")
    if platform.python_implementation() != runtime.python_implementation or version != runtime.python_version:
        raise ValueError(f"artifact requires {runtime.python_implementation} {runtime.python_version}, "
                         f"host uses {platform.python_implementation()} {version}")


def inspect_image(name: str, runtime: Runtime) -> tuple[str, str] | None:
    completed = subprocess.run(
        ["docker", "image", "inspect", name], text=True, capture_output=True, timeout=DOCKER_INSPECT_TIMEOUT,
    )
    if completed.returncode:
        if "no such image" in completed.stderr.lower() or "no such object" in completed.stderr.lower():
            return None
        raise ValueError(f"cannot inspect Docker image {name}: {completed.stderr.strip()}")
    images: object = json.loads(completed.stdout)
    if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
        raise ValueError(f"invalid Docker image inspection for {name}")
    image = images[0]
    image_id = digest(image.get("Id"), "local image", docker=True)
    if (image.get("Os"), image.get("Architecture")) != ("linux", PLATFORMS[runtime.platform][1]):
        raise ValueError(f"Docker image {image_id} targets another platform than {runtime.platform}")
    fingerprint = runtime_fingerprint(image, image_id)
    if runtime.image_fingerprint:
        if fingerprint != runtime.image_fingerprint:
            raise ValueError(f"local image {image_id} does not match the declared image fingerprint")
    elif image_id not in {runtime.image_config_digest, runtime.image_manifest_digest}:
        raise ValueError(f"local image {image_id} does not match the declared image config or manifest")
    return image_id, fingerprint


def find_image(artifact: Artifact, runtime: Runtime) -> tuple[str, str] | None:
    for immutable_id in dict.fromkeys((runtime.image_manifest_digest, runtime.image_config_digest)):
        if immutable_id and (image := inspect_image(immutable_id, runtime)) is not None:
            return image
    return None


def image_stream_command(artifact: Artifact) -> list[str]:
    program = "zstd" if artifact.image_archive.endswith(".zst") else "gzip"
    if not shutil.which(program):
        raise ValueError(f"{program} is required to decompress {artifact.image_archive}")
    return [program, "-dc", str(artifact.directory / artifact.image_archive)]


def load_image(artifact: Artifact, runtime: Runtime) -> tuple[str, str]:
    if image := find_image(artifact, runtime):
        return image
    with subprocess.Popen(image_stream_command(artifact), stdout=subprocess.PIPE) as decompressor:
        if decompressor.stdout is None:
            raise RuntimeError("image decompressor output unavailable")
        try:
            subprocess.run(["docker", "load"], stdin=decompressor.stdout, check=True)
        finally:
            decompressor.stdout.close()
        if decompressor.wait():
            raise ValueError(f"cannot decompress {artifact.image_archive}")
    image = find_image(artifact, runtime)
    if image is None and runtime.image_fingerprint:
        image = inspect_image(artifact.image_name, runtime)
    if image is None:
        raise ValueError(f"Docker load did not expose the verified image in {artifact.image_archive}")
    return image


def legacy_image_identity(artifact: Artifact, runtime: Runtime) -> Runtime:
    if runtime.image_config_digest:
        return runtime
    from image_archive_platform import image_identity
    with subprocess.Popen(image_stream_command(artifact), stdout=subprocess.PIPE) as decompressor:
        if decompressor.stdout is None:
            raise RuntimeError("image decompressor output unavailable")
        with decompressor.stdout:
            image_platform, config_digest, manifest_digest = image_identity(decompressor.stdout)
        if decompressor.wait():
            raise ValueError(f"cannot decompress {artifact.image_archive}")
    if image_platform != runtime.platform:
        raise ValueError("legacy Docker archive platform differs from the bundle")
    return replace(runtime, image_config_digest=config_digest, image_manifest_digest=manifest_digest)


def installed_runtime_file(root: Path) -> dict[str, str]:
    path = root / RUNTIME_ENV
    fields: dict[str, str] = {}
    for line in regular_path(path).read_text(encoding="utf-8").splitlines():
        words = shlex.split(line, comments=True)
        if not words:
            continue
        if len(words) != 2 or words[0] != "export":
            raise ValueError(f"unsupported runtime assignment in {path}")
        key, separator, value = words[1].partition("=")
        if not separator or key not in {"HF_CACHE", "VLLM_IMAGE", "RAY_VERSION"} or key in fields:
            raise ValueError(f"unsupported runtime assignment in {path}")
        fields[key] = value
    return fields


def verify_client(python: Path, stage: Path, lock: Path, runtime: Runtime, manifest: Path) -> str:
    pins = validated_lock(lock, runtime)
    if not python.is_file():
        raise ValueError(f"client interpreter is missing: {python}; install a compatible full bundle")
    subprocess.run(
        [str(python), str(stage / "scripts/check_environment.py"), "--lock", str(lock), "--manifest", str(manifest)],
        env=offline_environment(), cwd=stage, check=True, timeout=PYTHON_COMMAND_TIMEOUT,
    )
    report = source.read_mapping(manifest)
    interpreter = report.get("python")
    installed = report.get("installed_distributions")
    if not isinstance(interpreter, dict) or interpreter.get("implementation") != runtime.python_implementation \
            or not str(interpreter.get("version", "")).startswith(runtime.python_version + ".") \
            or not isinstance(installed, list):
        raise ValueError("installed client interpreter has an incompatible Python ABI")
    distributions: dict[str, str] = {}
    for record in installed:
        if not isinstance(record, dict):
            raise ValueError("invalid installed distribution inventory")
        name, version = record.get("normalized_name"), record.get("version")
        if not isinstance(name, str) or not isinstance(version, str) or name in distributions:
            raise ValueError(f"invalid or duplicate installed distribution: {name!r}")
        distributions[name] = version
    if missing := sorted(pins.items() - distributions.items()):
        raise ValueError("installed client dependencies differ from the lock: " +
                         ", ".join(f"{name}=={version}" for name, version in missing))
    if extra := sorted(distributions.keys() - pins.keys() - OPTIONAL_ENVIRONMENT_DISTRIBUTIONS):
        raise ValueError("client environment has distributions outside the lock: " + ", ".join(extra))
    return digest(report.get("installed_distributions_sha256"), "installed client distributions")


def create_client(artifact: Artifact, runtime: Runtime, environment: Path, lock: Path, stage: Path,
                  manifest: Path) -> str:
    pins = validated_lock(lock, runtime)
    environment_variables = offline_environment()
    subprocess.run([sys.executable, "-m", "venv", str(environment)],
                   env=environment_variables, check=True, timeout=PYTHON_COMMAND_TIMEOUT)
    python = environment / "bin/python"
    checksums: dict[str, list[str]] = {name: [] for name in pins}
    for wheel, checksum in runtime.wheelhouse.items():
        name, _ = wheel_pin(wheel, runtime)
        checksums[name].append(checksum)
    requirements = manifest.with_name("install-requirements.txt")
    with requirements.open("x", encoding="utf-8") as handle:
        for name, version in pins.items():
            hashes = " ".join(f"--hash=sha256:{checksum}" for checksum in sorted(checksums[name]))
            handle.write(f"{name}=={version} {hashes}\n")
    subprocess.run(
        [str(python), "-I", "-m", "pip", "install", "--no-deps", "--no-index", "--require-hashes",
         "--find-links", str(artifact.directory / "wheels"), "--requirement", str(requirements)],
        env=environment_variables, check=True, timeout=PYTHON_COMMAND_TIMEOUT,
    )
    return verify_client(python, stage, lock, runtime, manifest)


def verify_live_runtime(root: Path, stage: Path, runtime: Runtime, manifest: Path,
                        receipt: dict[str, object] | None = None) -> tuple[str, str, str]:
    fields = installed_runtime_file(root)
    image_id = digest(fields.get("VLLM_IMAGE"), "installed local Docker image", docker=True)
    if fields.get("RAY_VERSION") != runtime.ray_version:
        raise ValueError("installed Ray pin differs from the required runtime")
    image = inspect_image(image_id, runtime)
    if image is None:
        raise ValueError(f"installed Docker image {image_id} is missing; install the matching full bundle")
    distributions = verify_client(root / f"{ENVIRONMENT_LINK}/bin/python", stage, root / LOCK_NAME, runtime, manifest)
    if receipt is not None and (
        receipt.get("client_distributions_sha256") != distributions
        or receipt.get("local_image_id") != image_id
        or receipt.get("installed_image_fingerprint") != image[1]
    ):
        raise ValueError("installed Docker or client runtime differs from its release receipt")
    return image_id, image[1], distributions


def check_source(root: Path, release: source.Release) -> None:
    for entry in release.files:
        try:
            matches = source.SourceFile.inspect(root, entry.path) == entry
        except (OSError, ValueError):
            matches = False
        if not matches:
            raise ValueError(f"managed source file is missing or locally modified: {entry.path}")


def check_source_collisions(root: Path, before: source.Release, after: source.Release) -> None:
    old = {entry.path for entry in before.files}
    for entry in after.files:
        if entry.path in old:
            continue
        relative = PurePosixPath(entry.path)
        if any(parent.as_posix() in old for parent in relative.parents):
            continue
        path = source.destination(root, entry.path)
        if not path_exists(path):
            continue
        if path.is_dir() and not path.is_symlink():
            managed = [name for name in old if name.startswith(entry.path + "/")]
            allowed = {raw.as_posix() for name in managed for raw in (PurePosixPath(name), *PurePosixPath(name).parents)}
            if managed and all(child.relative_to(root).as_posix() in allowed for child in path.rglob("*")):
                continue
        raise ValueError(f"release would replace an unrelated local path: {entry.path}")


def cache_location() -> Path:
    cache = Path(os.environ.get("HF_CACHE") or "~/.cache/huggingface").expanduser()
    if not cache.is_absolute() or cache == Path("/") or "\n" in str(cache):
        raise ValueError("HF_CACHE must resolve to an absolute cache path")
    return cache.resolve()


def model_member_path(member: tarfile.TarInfo) -> PurePosixPath:
    name = member.name.rstrip("/")
    relative = PurePosixPath(name)
    if not relative.parts or relative.parts[0] != "hub" or relative.as_posix() != name \
            or ".." in relative.parts or "\\" in name or relative.parts[:2] in {("hub", "token"), ("hub", ".locks")} \
            or not (member.isdir() or member.isfile() or member.issym() or member.islnk()):
        raise ValueError(f"invalid model archive entry: {member.name!r}")
    return relative


def import_model_cache(archive_path: Path, cache: Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".offline-model-", dir=cache) as temporary:
        stage = Path(temporary)
        seen: set[PurePosixPath] = set()
        with tarfile.open(archive_path, "r:") as archive:
            for member in archive:
                name = model_member_path(member)
                if name in seen or any((stage / parent).is_symlink() for parent in name.parents):
                    raise ValueError(f"duplicate model cache entry or symlink parent: {name}")
                seen.add(name)
                if member.islnk():
                    link = PurePosixPath(member.linkname)
                    if link not in seen or link == name or not (stage / link).is_file() or (stage / link).is_symlink():
                        raise ValueError(f"invalid model cache hard link: {member.name}")
                archive.extract(member, path=stage, filter="data")
        for current, subdirectories, filenames in os.walk(stage, followlinks=False):
            for name in sorted(subdirectories + filenames):
                path = Path(current) / name
                relative_path = path.relative_to(stage)
                target = cache / relative_path
                if any((cache / parent).is_symlink() for parent in relative_path.parents):
                    raise ValueError(f"model cache path has an existing symlink parent: {target}")
                if path.is_dir() and not path.is_symlink():
                    target.mkdir(exist_ok=True)
                    if target.is_symlink() or not target.is_dir():
                        raise ValueError(f"model cache directory conflicts with {target}")
                    continue
                if path.is_symlink() and not (target.parent / os.readlink(path)).resolve().is_relative_to(cache):
                    raise ValueError(f"model cache link escapes through an existing entry: {target}")
                if not path_exists(target):
                    try:
                        os.link(path, target, follow_symlinks=False)
                    except FileExistsError:
                        pass
                if path.is_symlink():
                    matches = target.is_symlink() and os.readlink(path) == os.readlink(target) \
                        and target.resolve(strict=False).is_relative_to(cache)
                else:
                    matches = target.is_file() and not target.is_symlink() \
                        and source.sha256_file(path) == source.sha256_file(target)
                if not matches:
                    raise ValueError(f"model cache content conflicts with {target}")


def check_disk(path: Path, bytes_required: int, operation: str) -> None:
    parent = existing_parent(path)
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        raise ValueError(f"{operation} directory is unavailable or not writable: {parent}")
    bytes_free = shutil.disk_usage(parent).free
    if bytes_free < bytes_required:
        raise ValueError(f"insufficient disk space for {operation} at {parent}: "
                         f"need {bytes_required} bytes, have {bytes_free} bytes")


def environment_kind(root: Path) -> str:
    environment = root / ENVIRONMENT_LINK
    if not path_exists(environment):
        return "absent"
    if environment.is_symlink():
        return "symlink"
    if environment.is_dir():
        return "directory"
    raise ValueError(f"client environment path is neither a directory nor a symlink: {environment}")


def check_installation_paths(root: Path) -> None:
    for name in (INSTALL_STATE, ".offline-release.lock", source.TRANSACTION_FILENAME, *RECEIPT_FIELDS):
        path = root / name
        if path_exists(path) and (path.is_symlink() or not (path.is_dir() if name == INSTALL_STATE else path.is_file())):
            raise ValueError(f"unexpected installation state path: {path}")
    environment_kind(root)


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class Recovery:
    directory: Path
    before: source.Release
    after: source.Release
    observed: source.Release
    new_environment: str
    previous_environment: str
    previous_link: str


def inspect_recovery(root: Path, stage: Path) -> Recovery | None:
    journal = root / source.TRANSACTION_FILENAME
    if not path_exists(journal):
        return None
    settings = source.read_mapping(journal)
    if "cluster_transaction_version" not in settings:
        raise ValueError("a legacy source update was interrupted; run offline/source_release.py rollback first")
    directory_name = settings.get("directory")
    new_environment = settings.get("new_environment")
    previous_environment = settings.get("previous_environment")
    previous_link = settings.get("previous_link")
    if settings["cluster_transaction_version"] != 1 \
            or not isinstance(directory_name, str) or not re.fullmatch(r"transaction-[a-z0-9_]+", directory_name) \
            or not isinstance(new_environment, str) or (new_environment and not re.fullmatch(
                rf"{re.escape(INSTALL_STATE)}/client-[a-z0-9_]+", new_environment)) \
            or previous_environment not in ("absent", "symlink", "directory") or not isinstance(previous_link, str):
        raise ValueError("invalid interrupted cluster release journal")
    directory = root / INSTALL_STATE / directory_name
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"interrupted release state is missing: {directory}")
    before = source.Release.read(regular_path(directory / "before.json"))
    after = source.Release.read(regular_path(directory / "after.json"))
    if settings.get("previous_source_sha256") != before.source_sha256 \
            or settings.get("target_source_sha256") != after.source_sha256:
        raise ValueError("interrupted release journal source identity differs from its backups")
    archive = regular_path(directory / source.SOURCE_ARCHIVE)
    if source.sha256_file(archive) != before.archive_sha256 or source.extract_source(archive, stage) != before.files:
        raise ValueError("interrupted release backup differs from its source manifest")
    known_before = {entry.path: entry for entry in before.files}
    known_after = {entry.path: entry for entry in after.files}
    affected = known_before.keys() | known_after.keys()
    observed: list[source.SourceFile] = []
    for name in sorted(affected):
        path = root / name
        if parent := source.symlink_parent(root, name):
            if parent not in affected:
                raise ValueError(f"cannot recover over an unrelated local path: {parent}")
            continue
        if not path_exists(path):
            continue
        if path.is_dir() and not path.is_symlink() and any(child.startswith(name + "/") for child in affected):
            continue
        entry = source.SourceFile.inspect(root, name)
        if entry not in (known_before.get(name), known_after.get(name)):
            raise ValueError(f"cannot recover over a local edit: {name}")
        observed.append(entry)
    current = replace(before, files=tuple(observed))
    check_source_collisions(root, current, before)
    if new_environment:
        kind = environment_kind(root)
        environment = root / ENVIRONMENT_LINK
        backup = directory / ENVIRONMENT_LINK
        if path_exists(backup) and (previous_environment != "directory" or backup.is_symlink() or not backup.is_dir()):
            raise ValueError("invalid interrupted client environment backup")
        if kind == "symlink" and os.readlink(environment) not in {new_environment, previous_link}:
            raise ValueError("cannot recover over a local client environment change")
        if kind == "directory" and (previous_environment != "directory" or path_exists(backup)):
            raise ValueError("cannot recover over a local client environment directory")
        if previous_environment == "directory" and not path_exists(backup) and kind != "directory":
            raise ValueError("interrupted release lost the prior client environment")
    for name in RECEIPT_FIELDS:
        before_path = directory / "prior" / name
        after_path = directory / "next" / name
        known = {source.sha256_file(regular_path(path)) if path_exists(path) else ""
                 for path in (before_path, after_path)}
        path = root / name
        actual = source.sha256_file(regular_path(path)) if path_exists(path) else ""
        if actual not in known:
            raise ValueError(f"cannot recover over a local metadata change: {name}")
    return Recovery(directory, before, after, current, new_environment, previous_environment, previous_link)


def copy_atomic(origin: Path, path: Path) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".offline-publish-", dir=path.parent)
    os.close(descriptor)
    try:
        shutil.copy2(origin, temporary)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def select_environment(environment: Path, target: str) -> None:
    with tempfile.TemporaryDirectory(prefix=".offline-link-", dir=environment.parent) as temporary:
        link = Path(temporary) / "environment"
        link.symlink_to(target)
        os.replace(link, environment)


def finish_recovery(root: Path, stage: Path, recovery: Recovery) -> None:
    source.activate_tree(root, stage, recovery.observed, recovery.before)
    check_source(root, recovery.before)
    if recovery.new_environment:
        environment = root / ENVIRONMENT_LINK
        if recovery.previous_environment == "symlink":
            select_environment(environment, recovery.previous_link)
        elif recovery.previous_environment == "absent":
            environment.unlink(missing_ok=True)
        else:
            backup = recovery.directory / ENVIRONMENT_LINK
            if path_exists(backup):
                environment.unlink(missing_ok=True)
                os.rename(backup, environment)
    for name in RECEIPT_FIELDS:
        backup = recovery.directory / "prior" / name
        if path_exists(backup):
            copy_atomic(backup, root / name)
        else:
            (root / name).unlink(missing_ok=True)
    (root / source.TRANSACTION_FILENAME).unlink()
    sync_directory(root)
    print(f"recovered prior source {recovery.before.source_sha256}")


def activate(root: Path, stage: Path, before: source.Release, artifact: Artifact, runtime: Runtime,
             image_id: str, fingerprint: str, environment: Path | None,
             distributions: str, cache: Path | None) -> None:
    target = artifact.source
    directory = Path(tempfile.mkdtemp(prefix="transaction-", dir=root / INSTALL_STATE))
    (directory / "prior").mkdir()
    (directory / "next").mkdir()
    for name in RECEIPT_FIELDS:
        if path_exists(root / name):
            shutil.copy2(regular_path(root / name), directory / "prior" / name)
    archive = directory / source.SOURCE_ARCHIVE
    source.write_archive(root, before.files, archive)
    source.write_json(directory / "before.json", replace(before, archive_sha256=source.sha256_file(archive)).serialize())
    source.write_json(directory / "after.json", target.serialize())
    prior_environment = environment_kind(root)
    environment_path = root / ENVIRONMENT_LINK
    requested_link = environment.relative_to(root).as_posix() if environment else ""
    previous_link = os.readlink(environment_path) if prior_environment == "symlink" else ""
    resulting_receipt = {
        **replace(target, previous_source_sha256=before.source_sha256, previous_snapshot_sha256="",
                  is_delta=False).serialize(),
        "installed_utc": datetime.now(timezone.utc).isoformat(),
        "cluster_runtime": asdict(runtime), "cluster_artifact_sha256": artifact.identity,
        "client_distributions_sha256": distributions, "local_image_id": image_id,
        "installed_image_fingerprint": fingerprint,
    }
    source.write_json(directory / "next" / source.RECEIPT_FILENAME, resulting_receipt)
    fields = {"VLLM_IMAGE": image_id, "RAY_VERSION": runtime.ray_version}
    if cache is not None:
        fields["HF_CACHE"] = str(cache)
    elif path_exists(root / RUNTIME_ENV):
        prior_cache = installed_runtime_file(root).get("HF_CACHE")
        if prior_cache is not None:
            fields["HF_CACHE"] = prior_cache
    (directory / "next" / RUNTIME_ENV).write_text(
        "".join(f"export {key}={shlex.quote(value)}\n" for key, value in fields.items()), encoding="utf-8",
    )
    check_source(root, before)
    check_source_collisions(root, before, target)
    with archive.open("rb") as handle:
        os.fsync(handle.fileno())
    sync_directory(directory)
    source.write_json(root / source.TRANSACTION_FILENAME, {
        "cluster_transaction_version": 1, "directory": directory.name,
        "previous_source_sha256": before.source_sha256, "target_source_sha256": target.source_sha256,
        "artifact_sha256": artifact.identity,
        "previous_environment": prior_environment, "previous_link": previous_link, "new_environment": requested_link,
    })
    sync_directory(root)
    try:
        source.activate_tree(root, stage, before, target)
        if environment is not None:
            if prior_environment == "directory":
                os.rename(environment_path, directory / ENVIRONMENT_LINK)
            select_environment(environment_path, requested_link)
        copy_atomic(directory / "next" / RUNTIME_ENV, root / RUNTIME_ENV)
        check_source(root, target)
        final_manifest = directory / "next" / CLIENT_MANIFEST
        verify_live_runtime(root, stage, runtime, final_manifest, resulting_receipt)
        for name in (CLIENT_MANIFEST, source.RECEIPT_FILENAME):
            copy_atomic(directory / "next" / name, root / name)
        (root / source.TRANSACTION_FILENAME).unlink()
        sync_directory(root)
    except BaseException:
        with tempfile.TemporaryDirectory(prefix="cluster-recovery-") as temporary:
            extracted = Path(temporary)
            if recovery := inspect_recovery(root, extracted):
                finish_recovery(root, extracted, recovery)
        raise


def prior_release(root: Path, artifact: Artifact, command: TransactionCommand) -> tuple[source.Release, dict[str, object]]:
    receipt = root / source.RECEIPT_FILENAME
    if path_exists(receipt):
        previous = source.Release.read(receipt)
        if artifact.kind == "config":
            # A config deployment reconciles edited or deleted managed configs.
            # Back up the observed files so a failed activation restores them.
            retained = tuple(entry for entry in previous.files if not entry.path.startswith("configs/"))
            check_source(root, replace(previous, files=retained))
            config_paths = {entry.path for entry in previous.files if entry.path.startswith("configs/")}
            config_paths.update(entry.path for entry in artifact.source.files)
            observed: list[source.SourceFile] = []
            for name in sorted(config_paths):
                path = source.destination(root, name)
                if path_exists(path):
                    if path.is_dir() and not path.is_symlink():
                        continue
                    entry = source.SourceFile.inspect(root, name)
                    if not is_config_file(entry):
                        raise ValueError(f"config deployment requires a regular file: {name}")
                    observed.append(entry)
            return replace(previous, files=tuple(sorted((*retained, *observed), key=lambda entry: entry.path))), \
                source.read_mapping(receipt)
        check_source(root, previous)
        return previous, source.read_mapping(receipt)
    if command == "patch":
        raise ValueError("node has no release receipt; register or install the corresponding bundle")
    if command == "register":
        check_source(root, artifact.source)
        return artifact.source, {}
    existing: list[source.SourceFile] = []
    for entry in artifact.source.files:
        path = root / entry.path
        if path_exists(path) and (path.is_file() or path.is_symlink()):
            existing.append(source.SourceFile.inspect(root, entry.path))
    return source.Release(tuple(existing), {}, ""), {}


def retained_baseline(root: Path, stage: Path, artifact: Artifact, before: source.Release) -> Artifact:
    target = artifact.source
    if target.previous_source_sha256 != before.source_sha256 or target.dependencies != before.dependencies:
        raise ValueError("legacy source delta requires its exact installed source and runtime baseline")
    source.verify_payload(artifact.directory, target, stage, before)
    source.complete_source(stage, root, before, target)
    return replace(artifact, kind="snapshot", source=replace(target, is_delta=False))


def verify_registration(root: Path, stage: Path, artifact: Artifact, before: source.Release,
                        runtime: Runtime, receipt: dict[str, object],
                        manifest: Path) -> tuple[str, str, str]:
    if before.dependencies != artifact.source.dependencies:
        raise ValueError("registered source uses a different bundle runtime; supply its original full bundle")
    for name, checksum in runtime.image_inputs.items():
        if source.sha256_file(root / name) != checksum:
            raise ValueError(f"installed image build input differs from bundle: {name}")
    current = receipt.get("cluster_runtime")
    if current is not None and Runtime.parse(current).differences(runtime):
        raise ValueError("installed runtime receipt does not match the reference bundle")
    return verify_live_runtime(root, stage, runtime, manifest, receipt if current is not None else None)


def preflight_disk(root: Path, stage: Path, artifact: Artifact, runtime: Runtime,
                   before: source.Release | None, cache: Path | None) -> None:
    source_bytes = sum((stage / entry.path).stat().st_size for entry in artifact.source.files if entry.kind == "file")
    backup_bytes = sum((root / entry.path).stat().st_size for entry in before.files if entry.kind == "file") if before else 0
    wheel_bytes = 0
    if artifact.has_client_update:
        for name in runtime.wheelhouse:
            with zipfile.ZipFile(artifact.directory / name) as wheel:
                wheel_bytes += sum(member.file_size for member in wheel.infolist())
    check_disk(root, source_bytes + backup_bytes + wheel_bytes, "source, journal, and client staging")
    if artifact.kind == "bundle":
        if find_image(artifact, runtime) is None:
            image_stream_command(artifact)
            docker_root = Path(docker_output(["info", "--format", "{{.DockerRootDir}}"]).strip())
            if not docker_root.is_absolute() or not docker_root.is_dir():
                raise ValueError(f"Docker image storage path is unavailable: {docker_root}")
            if shutil.disk_usage(docker_root).free < (artifact.directory / artifact.image_archive).stat().st_size:
                raise ValueError(f"insufficient disk space for Docker image load at {docker_root}")
        if cache is not None:
            check_disk(cache, (artifact.directory / artifact.model_archive).stat().st_size, "model cache staging")


def apply_node_release(command: TransactionCommand, root: Path, stage: Path, work: Path,
                       artifact: Artifact, check_only: bool, container: str) -> None:
    before, receipt = prior_release(root, artifact, command)
    current_runtime = Runtime.parse(receipt["cluster_runtime"]) if "cluster_runtime" in receipt else None
    if artifact.kind == "config":
        if current_runtime is None:
            raise ValueError("config patch requires an installed and registered harness")
        retained = tuple(entry for entry in before.files if not entry.path.startswith("configs/"))
        for entry in retained:
            source.copy_source_file(root, stage, entry)
        entries = tuple(sorted((*retained, *artifact.source.files), key=lambda entry: entry.path))
        archive = work / source.SOURCE_ARCHIVE
        source.write_archive(stage, entries, archive)
        target = source.Release(entries, before.dependencies, source.sha256_file(archive),
                                source_commit=before.source_commit)
        artifact = replace(artifact, source=target, required=current_runtime, runtime=current_runtime)
        validate_runtime_source(stage, current_runtime)
    if artifact.kind == "delta":
        if current_runtime is None:
            raise ValueError("register the current bundle runtime before applying a legacy delta from the head")
        artifact = retained_baseline(root, stage, artifact, before)
        artifact = replace(artifact, required=current_runtime, runtime=current_runtime)
        validate_runtime_source(stage, current_runtime)
    runtime = artifact.runtime
    if runtime is None:
        raise ValueError("artifact does not declare a usable runtime")
    verify_python(runtime)
    client_manifest = work / CLIENT_MANIFEST
    if command == "register":
        image_id, fingerprint, distributions = verify_registration(root, stage, artifact, before, runtime, receipt, client_manifest)
        if current_runtime is not None:
            print(f"already registered source {before.source_sha256}")
            return
        print(f"{'would register' if check_only else 'registered'} source {before.source_sha256} "
              f"with local image {image_id}")
        if not check_only:
            source.cache_source(root, before, root)
            source.write_json(root / source.RECEIPT_FILENAME, {
                **before.serialize(), "installed_utc": datetime.now(timezone.utc).isoformat(),
                "cluster_runtime": asdict(runtime), "cluster_artifact_sha256": artifact.identity,
                "client_distributions_sha256": distributions, "local_image_id": image_id,
                "installed_image_fingerprint": fingerprint,
            })
        return

    cache = cache_location() if artifact.model_archive else None
    cache_matches = cache is None or (path_exists(root / RUNTIME_ENV)
                                      and installed_runtime_file(root).get("HF_CACHE") == str(cache))
    if current_runtime is not None and not current_runtime.differences(runtime) \
            and current_runtime.wheelhouse == runtime.wheelhouse and cache_matches \
            and before.source_sha256 == artifact.source.source_sha256 \
            and receipt.get("source_sha256") == before.source_sha256 \
            and (command == "patch" or receipt.get("cluster_artifact_sha256") == artifact.identity):
        try:
            verify_live_runtime(root, stage, runtime, client_manifest, receipt)
        except (OSError, ValueError, subprocess.SubprocessError):
            if command == "patch":
                raise
        else:
            print(f"verified already installed source {before.source_sha256}")
            return

    if not (artifact.kind == "config" and check_only):
        check_idle(container)
    check_source_collisions(root, before, artifact.source)
    if command == "patch":
        required = artifact.required
        if required is None or current_runtime is None:
            raise ValueError("register the installed runtime or install the reference bundle before patching")
        if differences := current_runtime.differences(required):
            raise ValueError("installed runtime is incompatible with the patch: " + ", ".join(differences))
        image_id, fingerprint, distributions = verify_live_runtime(root, stage, required, client_manifest, receipt)
    preflight_disk(root, stage, artifact, runtime, before, cache)
    source.report_changes(before.files, artifact.source.files)
    print(f"{'would activate' if check_only else 'activating'} source {artifact.source.source_sha256} "
          f"from artifact {artifact.identity}; Ray {runtime.ray_version}; client lock {runtime.client_lock_sha256}")
    if check_only:
        return
    if artifact.kind == "bundle":
        image_id, fingerprint = load_image(artifact, runtime)
        if cache is not None:
            import_model_cache(artifact.directory / artifact.model_archive, cache)
    state = root / INSTALL_STATE
    state.mkdir(mode=0o700, exist_ok=True)
    environment = None
    if artifact.has_client_update:
        environment = Path(tempfile.mkdtemp(prefix="client-", dir=state))
        distributions = create_client(artifact, runtime, environment, stage / LOCK_NAME, stage, client_manifest)
    activate(root, stage, before, artifact, runtime, image_id, fingerprint, environment,
             distributions, cache)
    print(f"installed source {artifact.source.source_sha256}, image {image_id}, client lock {runtime.client_lock_sha256}")


def node_operation(command: TransactionCommand, root: Path, directory: Path, identity: str,
                   container: str, check_only: bool) -> None:
    if root == Path("/") or not CONTAINER_NAME.fullmatch(container):
        raise ValueError("invalid source directory or Ray container")
    if directory != directory.resolve(strict=True):
        raise ValueError(f"shared artifact resolves to a different path on this host: {directory}")
    if root.is_relative_to(directory) or directory.is_relative_to(root):
        raise ValueError("the installed source and the shared release artifact must use separate paths")
    check_installation_paths(root)
    with tempfile.TemporaryDirectory(prefix="cluster-node-") as temporary:
        work = Path(temporary)
        stage = work / "source"
        stage.mkdir()
        artifact = read_artifact(directory, stage, identity)
        if (command == "patch") == (artifact.kind == "bundle"):
            expected = "a source snapshot or legacy delta" if command == "patch" else "a full bundle"
            raise ValueError(f"{command} requires {expected}")
        recovery_stage = work / "recovery"
        recovery_stage.mkdir()
        previous_script = root / "scripts/connectx_env.sh"
        if artifact.kind == "delta" and not previous_script.is_file():
            raise ValueError("legacy delta requires the installed harness")
        with resource_lock(configured_lock(root, stage), check_only):
            if check_only:
                if recovery := inspect_recovery(root, recovery_stage):
                    if command == "register":
                        raise ValueError("retry the interrupted install or patch before registration")
                    if artifact.runtime is None and artifact.kind != "config":
                        raise ValueError("retry the original interrupted operation before applying a legacy delta")
                    check_idle(container)
                    if artifact.runtime is not None:
                        verify_python(artifact.runtime)
                        cache = cache_location() if artifact.model_archive else None
                        preflight_disk(root, stage, artifact, artifact.runtime, None, cache)
                    print(f"would recover interrupted source {recovery.before.source_sha256} "
                          f"before reconciling to {artifact.source.source_sha256}")
                else:
                    apply_node_release(command, root, stage, work, artifact, True, container)
                return
            if command != "install" and not root.is_dir():
                raise ValueError(f"installed source directory is missing: {root}")
            if not root.exists():
                check_disk(root, 0, "installation")
                check_idle(container)
                root.mkdir(parents=True)
            with source.installation_lock(root):
                check_installation_paths(root)
                if recovery := inspect_recovery(root, recovery_stage):
                    if command == "register":
                        raise ValueError("retry the interrupted install or patch before registration")
                    check_idle(container)
                    finish_recovery(root, recovery_stage, recovery)
                apply_node_release(command, root, stage, work, artifact, False, container)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build-patch")
    build.add_argument("--source", type=Path, required=True)
    build.add_argument("--base", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--include-client-deps", action="store_true")
    build.add_argument("--inventory", type=Path)
    configs = commands.add_parser("build-config")
    configs.add_argument("--source", type=Path, required=True)
    configs.add_argument("--inventory", type=Path, required=True)
    configs.add_argument("--output", type=Path, required=True)
    package = commands.add_parser("pack-backend")
    package.add_argument("--source", type=Path, required=True)
    package.add_argument("--output", type=Path, required=True)
    for command in ("install", "register", "patch"):
        operation = commands.add_parser(command)
        operation.add_argument("--source", type=Path, required=True)
        operation.add_argument("--artifact", type=Path, required=True)
        operation.add_argument("--identity", required=True)
        operation.add_argument("--container", default=DEFAULT_CONTAINER)
        operation.add_argument("--check", action="store_true")
    arguments = parser.parse_args(argv)
    try:
        root = arguments.source.expanduser().resolve()
        if arguments.command == "build-patch":
            build_patch(root, arguments.base.resolve(strict=True), arguments.output.absolute(),
                        arguments.include_client_deps, arguments.inventory)
        elif arguments.command == "build-config":
            build_config_patch(root, arguments.inventory.expanduser().resolve(strict=True), arguments.output.absolute())
        elif arguments.command == "pack-backend":
            pack_backend(root, arguments.output.absolute())
        else:
            node_operation(arguments.command, root, arguments.artifact.expanduser().absolute(),
                           arguments.identity, arguments.container, arguments.check)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"[cluster-release] {error}", file=sys.stderr)
        return 1
    return 0


def entrypoint() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()
