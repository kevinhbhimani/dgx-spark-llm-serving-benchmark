"""Verify and publish offline cluster artifacts and copies of experiment results."""
from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple

CHECKSUMS = "SHA256SUMS"
CONTROLLER_METADATA = "controller-release.json"
BUNDLE_METADATA = "BUNDLE_INFO"
PATCH_METADATA = "PATCH_INFO.json"
SOURCE_MANIFEST = "SOURCE_RELEASE.json"
SOURCE_ARCHIVE = "dgx-spark-benchmark-src.tar.gz"
CLIENT_LOCK = "requirements.lock"
TRANSFER_PREFIX = ".dgx-transfer-"
LOCK_NAME = f"{TRANSFER_PREFIX}lock"
HASH_PATTERN = re.compile(r"[0-9a-f]{64}")
LEDGER_PATTERN = re.compile(r"([0-9a-f]{64}) [ *](.+)")
SSH_TARGET_PATTERN = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.-]*")
AT_FDCWD = -100
RENAME_NOREPLACE = 1
SYMLINK_LIMIT = 40
IDENTITY_FIELDS = 6


class TransferError(ValueError):
    """An unsafe or incomplete transfer."""


class ArtifactTransfer(NamedTuple):
    summary: str
    identity: str


class Entry(NamedTuple):
    kind: str
    content: str
    identity: tuple[int, ...]


Inventory = dict[str, Entry]


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _identity(stat_result: os.stat_result) -> tuple[int, ...]:
    return (
        stat_result.st_dev, stat_result.st_ino, stat_result.st_mode,
        stat_result.st_size, stat_result.st_mtime_ns, stat_result.st_ctime_ns,
    )


def _safe_relative(name: str) -> bool:
    return bool(name and "\0" not in name and all(part not in ("", ".", "..") for part in name.split("/")))


def _basename(value: str) -> str:
    if "/" in value or not _safe_relative(value) or value.startswith(TRANSFER_PREFIX):
        raise TransferError(f"invalid transfer directory name: {value!r}")
    return value


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _check_links(entries: Inventory) -> None:
    for name, entry in entries.items():
        if entry.kind != "link":
            continue
        pending = deque(name.split("/"))
        resolved: list[str] = []
        traversals = 0
        while pending:
            part = pending.popleft()
            if part in ("", "."):
                continue
            if part == "..":
                if not resolved:
                    raise TransferError(f"symlink escapes the transferred tree: {name!r}")
                resolved.pop()
                continue
            nested = entries.get("/".join((*resolved, part)))
            if nested is None or nested.kind != "link":
                resolved.append(part)
                continue
            traversals += 1
            if traversals > SYMLINK_LIMIT:
                raise TransferError(f"symlink resolution exceeds {SYMLINK_LIMIT} links: {name!r}")
            if not nested.content or nested.content.startswith("/") or "\0" in nested.content:
                raise TransferError(f"symlink escapes the transferred tree: {name!r}")
            pending.extendleft(reversed(nested.content.split("/")))


def _inventory(root: Path) -> Inventory:
    entries: Inventory = {}

    def visit(parent: int | None, name: str, relative: str) -> None:
        listed = os.stat(name, dir_fd=parent, follow_symlinks=False)
        before = _identity(listed)
        if stat.S_ISLNK(listed.st_mode) and relative:
            entry = Entry("link", os.readlink(name, dir_fd=parent), before)
        elif stat.S_ISDIR(listed.st_mode):
            directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                if _identity(os.fstat(directory)) != before:
                    raise TransferError(f"source changed while inspecting {str(root / relative)!r}")
                directory_names = os.listdir(directory)
                for child in directory_names:
                    visit(directory, child, f"{relative}/{child}" if relative else child)
            finally:
                os.close(directory)
            entry = Entry("dir", "", before)
        elif stat.S_ISREG(listed.st_mode) and relative:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(descriptor, "rb") as file:
                if _identity(os.fstat(file.fileno())) != before:
                    raise TransferError(f"source changed while inspecting {str(root / relative)!r}")
                entry = Entry("file", hashlib.file_digest(file, "sha256").hexdigest(), before)
                if _identity(os.fstat(file.fileno())) != before:
                    raise TransferError(f"source changed while hashing {str(root / relative)!r}")
        else:
            raise TransferError(f"unsupported transfer entry: {str(root / relative)!r}")
        if _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != before:
            raise TransferError(f"source changed while inspecting {str(root / relative)!r}")
        entries[relative] = entry

    visit(None, os.fspath(root), "")
    _check_links(entries)
    return entries


def _contents(entries: Inventory) -> dict[str, tuple[str, str]]:
    return {name: (entry.kind, entry.content) for name, entry in entries.items()}


def _decode_inventory(value: object) -> Inventory:
    if not isinstance(value, dict):
        raise TransferError("invalid inventory from management head")
    decoded: Inventory = {}
    for name, entry in value.items():
        if not isinstance(name, str) or (name and not _safe_relative(name)):
            raise TransferError("invalid path in management head inventory")
        if not isinstance(entry, list) or len(entry) != 3:
            raise TransferError(f"invalid management head inventory entry: {name!r}")
        kind, content, identity = entry
        if (
            not isinstance(identity, list) or len(identity) != IDENTITY_FIELDS
            or any(type(field) is not int for field in identity)
            or not isinstance(content, str)
            or kind not in ("dir", "file", "link")
            or (kind == "file" and not HASH_PATTERN.fullmatch(content))
            or (kind == "dir" and content)
        ):
            raise TransferError(f"invalid management head inventory fields: {name!r}")
        decoded[name] = Entry(kind, content, tuple(identity))
    if "" not in decoded or decoded[""].kind != "dir":
        raise TransferError("management head inventory has no root directory")
    for name in decoded.keys() - {""}:
        parent = name.rpartition("/")[0]
        if parent not in decoded or decoded[parent].kind != "dir":
            raise TransferError(f"invalid parent directory in management head inventory: {name!r}")
    _check_links(decoded)
    return decoded


def _metadata(root: Path, files: dict[str, str], name: str) -> str:
    if name not in files:
        raise TransferError(f"artifact is missing {name}")
    descriptor = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise TransferError(f"invalid artifact metadata: {name}")
        content = file.read()
    if _digest(content) != files[name]:
        raise TransferError(f"artifact metadata changed while verifying: {name}")
    return content.decode("utf-8")


def _json_metadata(root: Path, files: dict[str, str], name: str) -> dict[str, object]:
    metadata = json.loads(_metadata(root, files, name))
    if not isinstance(metadata, dict):
        raise TransferError(f"invalid artifact metadata: {name}")
    return metadata


def _verify_artifact_metadata(root: Path, files: dict[str, str]) -> None:
    kinds = {CONTROLLER_METADATA, BUNDLE_METADATA, PATCH_METADATA}.intersection(files)
    if len(kinds) != 1:
        raise TransferError("artifact must contain exactly one format marker")
    kind = kinds.pop()
    wheels = {name: digest for name, digest in files.items() if name.startswith("wheels/")}
    if any(re.fullmatch(r"wheels/[A-Za-z0-9_.+-]+\.whl", name) is None for name in wheels):
        raise TransferError("invalid artifact wheelhouse path")
    if kind == CONTROLLER_METADATA:
        metadata = _json_metadata(root, files, kind)
        version = metadata.get("ansible_core")
        required = {
            "cluster.py", "cluster-release.pyz", "install-controller.sh",
            "cluster_management/controller-requirements.lock", "cluster_management/ansible/ansible.cfg",
        }
        if (
            type(metadata.get("schema_version")) is not int or metadata["schema_version"] != 1
            or metadata.get("platform") != "linux/arm64" or metadata.get("python") != "3.12"
            or not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            or not required <= files.keys() or not wheels
        ):
            raise TransferError("invalid controller release marker or incomplete controller wheelhouse")
        return
    if SOURCE_ARCHIVE not in files:
        raise TransferError(f"artifact is missing {SOURCE_ARCHIVE}")
    source_manifest: dict[str, object] = {}
    if SOURCE_MANIFEST in files:
        source_manifest = _json_metadata(root, files, SOURCE_MANIFEST)
        source_digest = source_manifest.get("source_sha256")
        if (
            type(source_manifest.get("schema_version")) is not int or source_manifest["schema_version"] != 1
            or source_manifest.get("archive_sha256") != files[SOURCE_ARCHIVE]
            or not isinstance(source_digest, str) or not HASH_PATTERN.fullmatch(source_digest)
            or not isinstance(source_manifest.get("files"), list)
        ):
            raise TransferError("source release does not match the artifact archive")
        if _digest(_json_bytes(source_manifest["files"])) != source_digest:
            raise TransferError("source release inventory checksum mismatch")
    if kind == PATCH_METADATA:
        if not source_manifest:
            raise TransferError(f"patch is missing {SOURCE_MANIFEST}")
        patch = _json_metadata(root, files, kind)
        if patch.get("target_source_sha256") != source_manifest["source_sha256"]:
            raise TransferError("patch identity differs from its source release")
        if patch.get("schema_version") == 2 and type(patch["schema_version"]) is int:
            required = patch.get("required_runtime")
            resulting = patch.get("resulting_runtime")
            reference = patch.get("reference_artifact_sha256")
            if (
                patch.get("kind") != "source-snapshot" or source_manifest.get("is_delta") is not False
                or not isinstance(required, dict) or not required or not isinstance(resulting, dict) or not resulting
                or not isinstance(reference, str) or not HASH_PATTERN.fullmatch(reference)
                or (bool(wheels) != (CLIENT_LOCK in files))
            ):
                raise TransferError("invalid source snapshot runtime metadata")
            client_fields = {"client_lock_sha256", "wheelhouse"}
            if {key: entry for key, entry in required.items() if key not in client_fields} != {
                key: entry for key, entry in resulting.items() if key not in client_fields
            }:
                raise TransferError("source snapshot changes the image, Ray, or Python runtime")
            if wheels:
                if resulting.get("client_lock_sha256") != files[CLIENT_LOCK] or resulting.get("wheelhouse") != wheels:
                    raise TransferError("snapshot client lock or wheelhouse differs from its runtime metadata")
            elif required != resulting:
                raise TransferError("source-only snapshot changes the client runtime")
        elif "schema_version" in patch or source_manifest.get("is_delta") is not True:
            raise TransferError("unsupported patch format")
        return
    bundle: dict[str, str] = {}
    for line in _metadata(root, files, kind).splitlines():
        key, separator, value = line.partition("=")
        if not separator or key in bundle:
            raise TransferError(f"invalid field in {kind}: {key!r}")
        bundle[key] = value
    image = bundle.get("image_archive", "")
    models = bundle.get("model_cache_archive")
    platform_arches = {"linux/arm64": "aarch64", "linux/amd64": "x86_64"}
    architecture = platform_arches.get(bundle.get("target_platform", ""))
    lock_digest = bundle.get("requirements_sha256", "")
    if (
        bundle.get("bundle_format") != "2" or architecture is None or bundle.get("target_arch") != architecture
        or bundle.get("source_archive") != SOURCE_ARCHIVE or bundle.get("requirements_file") != CLIENT_LOCK
        or not HASH_PATTERN.fullmatch(lock_digest) or (CLIENT_LOCK in files and files[CLIENT_LOCK] != lock_digest)
        or image not in ("vllm-ray-image.tar.gz", "vllm-ray-image.tar.zst") or image not in files
        or models not in ("none", "model-cache.tar") or (models == "model-cache.tar" and models not in files)
        or not {"install_offline.sh", "source_release.py"} <= files.keys()
        or not wheels
    ):
        raise TransferError("invalid offline bundle metadata or incomplete image, wheelhouse, or model cache")


def verify_artifact(source: Path) -> str:
    """Return the verified SHA-256 of the artifact's checksum ledger."""
    entries = _inventory(source)
    files = {name: entry.content for name, entry in entries.items() if entry.kind == "file"}
    if any(entry.kind == "link" for entry in entries.values()):
        raise TransferError(f"artifact contains symlinks: {str(source)!r}")
    records: dict[str, str] = {}
    for line in _metadata(source, files, CHECKSUMS).splitlines():
        match = LEDGER_PATTERN.fullmatch(line)
        if match is None:
            raise TransferError(f"invalid checksum entry in {str(source / CHECKSUMS)!r}")
        checksum, name = match.groups()
        name = name.removeprefix("./")
        if not _safe_relative(name) or name == CHECKSUMS or name in records or "\\" in name:
            raise TransferError(f"unsafe or duplicate checksum path: {name!r}")
        records[name] = checksum
        if name not in files or checksum != files[name]:
            raise TransferError(f"artifact checksum mismatch: {name!r}")
    ignored = {CHECKSUMS}
    if PATCH_METADATA in records and files.get(".gitignore") == _digest(b"*\n"):
        ignored.add(".gitignore")
    unexpected = files.keys() - records.keys() - ignored
    if unexpected:
        raise TransferError(f"unchecked artifact files: {sorted(unexpected)!r}")
    _verify_artifact_metadata(source, records)
    return files[CHECKSUMS]


def _rename_function() -> ctypes._CFuncPtr:
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as error:
        raise TransferError("this platform lacks atomic no-replace directory publication (renameat2)") from error
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    return rename


def publish_no_replace(source: Path, destination: Path) -> None:
    """Atomically publish a completed path without replacing an existing entry."""
    rename = _rename_function()
    if rename(AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(destination), RENAME_NOREPLACE) != 0:
        error = ctypes.get_errno()
        if error in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EXDEV):
            raise TransferError(f"atomic no-replace publication is unavailable at {str(destination.parent)!r}")
        raise OSError(error, os.strerror(error), destination)


def _probe_publication(parent: Path) -> None:
    with tempfile.TemporaryDirectory(prefix=TRANSFER_PREFIX, dir=parent) as temporary:
        probe = Path(temporary)
        source = probe / "source"
        existing = probe / "existing"
        source.mkdir()
        existing.mkdir()
        try:
            publish_no_replace(source, existing)
        except FileExistsError:
            pass
        else:
            raise TransferError(f"the filesystem replaced an existing directory under {str(parent)!r}")
        publish_no_replace(source, probe / "new")


def _check_destination(destination: Path) -> None:
    _rename_function()
    parent = destination.parent
    while not _present(parent):
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        raise TransferError(f"destination directory is unavailable or unwritable: {str(parent)!r}")


def _destination(path: Path) -> Path:
    expanded = path.expanduser()
    return expanded.parent.resolve() / _basename(expanded.name)


def _directory(path: Path) -> Path:
    expanded = path.expanduser()
    if not stat.S_ISDIR(expanded.lstat().st_mode):
        raise TransferError(f"source must be a directory: {str(expanded)!r}")
    canonical = expanded.resolve(strict=True)
    _basename(canonical.name)
    return canonical


@contextmanager
def _destination_lock(parent: Path) -> Iterator[None]:
    descriptor = os.open(
        parent / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
    )
    try:
        lock = os.fstat(descriptor)
        if not stat.S_ISREG(lock.st_mode) or lock.st_uid != os.getuid() or lock.st_mode & 0o077:
            raise TransferError(f"transfer lock is not private: {str(parent / LOCK_NAME)!r}")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _staging(destination: Path, transfer_id: str) -> Path:
    return destination.parent / f"{TRANSFER_PREFIX}{transfer_id[:32]}"


def _stage_payload(destination: Path, transfer_id: str) -> Path:
    staging = _staging(destination, transfer_id)
    staging.mkdir(mode=0o700, exist_ok=True)
    state = staging.lstat()
    if not stat.S_ISDIR(state.st_mode) or state.st_uid != os.getuid() or state.st_mode & 0o077:
        raise TransferError(f"transfer staging directory is not private: {str(staging)!r}")
    payload = staging / "payload"
    payload.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(payload.lstat().st_mode):
        raise TransferError(f"invalid partial transfer path: {str(payload)!r}")
    return payload


def _artifact_exists(destination: Path, expected: str) -> bool:
    if not _present(destination):
        return False
    try:
        actual = verify_artifact(destination)
    except (ValueError, OSError) as error:
        raise TransferError(f"destination conflict at {str(destination)!r}: {error}") from error
    if actual != expected:
        raise TransferError(f"destination conflict at {str(destination)!r}: existing artifact {actual} differs")
    return True


def _publish_artifact(destination: Path, expected: str, transfer_id: str) -> str:
    staging = _staging(destination, transfer_id)
    if _artifact_exists(destination, expected):
        with suppress(OSError):
            shutil.rmtree(staging)
        return "already published"
    payload = _stage_payload(destination, transfer_id)
    if verify_artifact(payload) != expected:
        raise TransferError(f"staged artifact identity changed: {str(payload)!r}")
    try:
        publish_no_replace(payload, destination)
    except FileExistsError:
        if _artifact_exists(destination, expected):
            with suppress(OSError):
                shutil.rmtree(staging)
            return "already published"
        raise
    with suppress(OSError):
        staging.rmdir()
    return "published"


def _run_copy(source: str, destination: str, *, remote_lock: Path | None = None) -> None:
    command = [
        "rsync", "-rltp", "--protect-args", "--safe-links", "--partial", "--checksum",
        "--delete", "--no-whole-file", "--chmod=ugo-s,o-t", "--rsh=ssh -T -oBatchMode=yes",
    ]
    if remote_lock is not None:
        command += [f"--rsync-path=flock -x -- {shlex.quote(str(remote_lock))} rsync"]
    # Explicit trailing separators identify directory contents to rsync.
    result = subprocess.run(
        [*command, "--", source.rstrip("/") + "/", destination.rstrip("/") + "/"],
        capture_output=True, text=True, errors="replace", check=False,
    )
    if result.returncode:
        raise TransferError(f"rsync exited {result.returncode}: {result.stderr.strip() or result.stdout.strip()}")


def _request(ssh_target: str, action: str, *arguments: str) -> object:
    if not SSH_TARGET_PATTERN.fullmatch(ssh_target):
        raise TransferError(f"invalid management head SSH destination: {ssh_target!r}")
    # The same fixed helper works before the first controller release is installed.
    script = Path(__file__).read_bytes() + f"\nraise SystemExit(remote_main({ascii([action, *arguments])}))\n".encode("ascii")
    result = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "--", ssh_target, "python3 -"],
        input=script, capture_output=True, check=False,
    )
    if result.returncode:
        raise TransferError(
            f"management head {ssh_target!r} {action} failed: {result.stderr.decode(errors='replace').strip()}"
        )
    try:
        return json.loads(result.stdout)
    except ValueError as error:
        raise TransferError(f"invalid {action} response from management head {ssh_target!r}") from error


def _head_path(value: object) -> Path:
    if (
        not isinstance(value, str) or not value.startswith("/") or "\0" in value
        or Path(value).as_posix() != value or ".." in PurePosixPath(value).parts
    ):
        raise TransferError("invalid absolute path from management head")
    return Path(value)


def _home_path(value: str) -> Path:
    if not value or "\0" in value or (value.startswith("~") and value != "~" and not value.startswith("~/")):
        raise TransferError(f"invalid management head path: {value!r}")
    return Path.home() / Path(value).expanduser()


def _locate_result(root: str, source: str) -> Path:
    if source.startswith("/"):
        return _directory(Path(source))
    if not _safe_relative(source):
        raise TransferError(f"invalid relative result path: {source!r}")
    base = _home_path(root).resolve(strict=True)
    located = _directory(base / source)
    if not located.is_relative_to(base):
        raise TransferError(f"relative result path escapes results root: {source!r}")
    return located


def _remote_action(arguments: argparse.Namespace) -> object:
    if arguments.action == "list":
        root = _home_path(arguments.root).resolve(strict=True)
        with os.scandir(root) as children:
            return sorted(
                entry.name for entry in children
                if not entry.name.startswith(TRANSFER_PREFIX) and entry.is_dir(follow_symlinks=False)
            )
    if arguments.action == "inspect":
        source = _locate_result(arguments.root, arguments.source)
        return [str(source), _inventory(source)]
    if not HASH_PATTERN.fullmatch(arguments.expected) or not HASH_PATTERN.fullmatch(arguments.transfer_id):
        raise TransferError("invalid remote transfer identity")
    destination = _home_path(arguments.parent).resolve() / _basename(arguments.name)
    if arguments.action == "check":
        is_published = _artifact_exists(destination, arguments.expected)
        if not is_published:
            _check_destination(destination)
        return ["already published" if is_published else "would publish", str(destination)]
    if arguments.action == "prepare":
        if _artifact_exists(destination, arguments.expected):
            return ["already published", str(destination)]
        _check_destination(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with _destination_lock(destination.parent):
            if _artifact_exists(destination, arguments.expected):
                return ["already published", str(destination)]
            _probe_publication(destination.parent)
            _stage_payload(destination, arguments.transfer_id)
        return ["ready", str(destination)]
    with _destination_lock(destination.parent):
        return [_publish_artifact(destination, arguments.expected, arguments.transfer_id), str(destination)]


def remote_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cluster transfer helper")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list").add_argument("root")
    inspect = actions.add_parser("inspect")
    inspect.add_argument("root")
    inspect.add_argument("source")
    for action in ("check", "prepare", "publish"):
        publication = actions.add_parser(action)
        for option in ("parent", "name", "expected", "transfer_id"):
            publication.add_argument(option)
    try:
        # Individual arguments can begin with a dash.
        args = parser.parse_args([argv[0], "--", *argv[1:]] if argv else argv)
        print(_json_bytes(_remote_action(args)).decode("ascii"))
    except (ValueError, OSError) as error:
        print(f"transfer: {error}", file=sys.stderr)
        return 1
    return 0


def _local_artifact(source: Path, parent: Path, check: bool) -> ArtifactTransfer:
    source = _directory(source)
    identity = verify_artifact(source)
    destination = parent.expanduser().resolve() / source.name
    if source == destination or _artifact_exists(destination, identity):
        return ArtifactTransfer(f"already published {str(destination)!r}", identity)
    if destination.is_relative_to(source):
        raise TransferError(f"artifact destination is inside source: {str(destination)!r}")
    _check_destination(destination)
    if check:
        return ArtifactTransfer(f"would publish {str(destination)!r}", identity)
    transfer_id = _digest(_json_bytes(["local", str(source), str(destination), identity]))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _destination_lock(destination.parent):
        if _artifact_exists(destination, identity):
            outcome = "already published"
        else:
            _probe_publication(destination.parent)
            payload = _stage_payload(destination, transfer_id)
            _run_copy(str(source), str(payload))
            outcome = _publish_artifact(destination, identity, transfer_id)
    return ArtifactTransfer(f"{outcome} {str(destination)!r}", identity)


def stage_artifact(source: Path, shared_root: Path, check: bool) -> ArtifactTransfer:
    return _local_artifact(source, shared_root, check)


def _publication_response(value: object, expected_name: str, statuses: tuple[str, ...]) -> tuple[str, Path]:
    if not isinstance(value, list) or len(value) != 2 or value[0] not in statuses:
        raise TransferError("invalid artifact publication response from management head")
    destination = _head_path(value[1])
    if destination.name != expected_name or not isinstance(value[0], str):
        raise TransferError("management head reported an unexpected artifact destination")
    return value[0], destination


def push_artifact(
    source: Path, ssh_target: str, head_directory: str, disk: Path | None, check: bool,
) -> ArtifactTransfer:
    if disk is not None:
        if not disk.expanduser().is_dir():
            raise TransferError(f"mounted disk destination must already exist: {str(disk)!r}")
        return _local_artifact(source, disk, check)
    source = _directory(source)
    identity = verify_artifact(source)
    transfer_id = _digest(_json_bytes(["push", socket.gethostname(), ssh_target, head_directory, str(source), identity]))
    arguments = (head_directory, source.name, identity, transfer_id)
    outcome, destination = _publication_response(
        _request(ssh_target, "check" if check else "prepare", *arguments),
        source.name, ("already published", "would publish") if check else ("already published", "ready"),
    )
    if outcome == "ready":
        payload = _staging(destination, transfer_id) / "payload"
        _run_copy(str(source), f"{ssh_target}:{payload}", remote_lock=destination.parent / LOCK_NAME)
        outcome, published = _publication_response(
            _request(ssh_target, "publish", str(destination.parent), *arguments[1:]),
            source.name, ("published", "already published"),
        )
        if published != destination:
            raise TransferError("management head artifact destination changed during transfer")
    return ArtifactTransfer(f"{outcome} {ssh_target}:{str(destination)!r}", identity)


def _inspect_result(ssh_target: str, results_root: str, head_source: str) -> tuple[Path, Inventory]:
    response = _request(ssh_target, "inspect", results_root, head_source)
    if not isinstance(response, list) or len(response) != 2:
        raise TransferError("invalid inspection response from management head")
    source = _head_path(response[0])
    _basename(source.name)
    return source, _decode_inventory(response[1])


def pull_results(
    head_source: str, destination: Path | None, ssh_target: str, results_root: str, check: bool,
) -> None:
    destination = _destination(destination) if destination is not None else None
    if destination is not None and _present(destination):
        raise TransferError(f"destination conflict at {str(destination)!r}")
    source, before = _inspect_result(ssh_target, results_root, head_source)
    if destination is None:
        destination = _destination(Path.cwd() / source.name)
    if _present(destination):
        raise TransferError(f"destination conflict at {str(destination)!r}")
    _check_destination(destination)
    content = _contents(before)
    fingerprint = _digest(_json_bytes(content))
    has_seal = any(
        content.get(name, ("", ""))[0] == "file"
        for name in ("campaign_manifest.json", "results/campaign_manifest.json")
    )
    description = f"{ssh_target}:{str(source)!r} to {str(destination)!r} (tree SHA256 {fingerprint}"
    description += ", campaign seal present)" if has_seal else ", unsealed)"
    if check:
        print(f"would copy {description}")
        return
    transfer_id = _digest(_json_bytes(["pull", ssh_target, str(source), str(destination), before]))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _destination_lock(destination.parent):
        if _present(destination):
            raise TransferError(f"destination conflict at {str(destination)!r}")
        _probe_publication(destination.parent)
        payload = _stage_payload(destination, transfer_id)
        _run_copy(f"{ssh_target}:{source}", str(payload))
        if _contents(_inventory(payload)) != content:
            raise TransferError(f"staged copy differs from the source inventory: {str(source)!r}")
        inspected_path, after = _inspect_result(ssh_target, results_root, head_source)
        if inspected_path != source or after != before:
            raise TransferError(f"result source changed during the transfer: {str(source)!r}")
        publish_no_replace(payload, destination)
        with suppress(OSError):
            payload.parent.rmdir()
    print(f"copied {description}")


def pull_sync(destination: Path, ssh_target: str, results_root: str, check: bool) -> bool:
    root = destination.expanduser().resolve()
    if _present(root) and not root.is_dir():
        raise TransferError(f"local results root is unavailable: {str(root)!r}")
    names = _request(ssh_target, "list", results_root)
    if not isinstance(names, list) or any(not isinstance(name, str) or _basename(name) != name for name in names):
        raise TransferError("invalid results directory listing from management head")
    if len(set(names)) != len(names):
        raise TransferError("duplicate names in results directory listing from management head")
    is_success = True
    for name in sorted(names):
        target = root / name
        try:
            if _present(target):
                print(f"skipped {name!r}: destination already exists at {str(target)!r}")
            else:
                pull_results(name, target, ssh_target, results_root, check)
        except (ValueError, OSError) as error:
            print(f"failed {name!r}: {error}", file=sys.stderr)
            is_success = False
    return is_success
