"""Private operation records and captured controller output."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def state_root() -> Path:
    path = Path.home() / ".local/state/dgx-cluster"
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise OSError(f"Controller state must be a private directory owned by the current account: {path}")
    return path


def controller_version(root: Path) -> str:
    ledger = root / "SHA256SUMS"
    if (root / "controller-release.json").is_file() and ledger.is_file():
        return hashlib.sha256(ledger.read_bytes()).hexdigest()
    digest = hashlib.sha256()
    for path in [root / "cluster.py", *sorted((root / "cluster_management").rglob("*"))]:
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            digest.update(path.relative_to(root).as_posix().encode())
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return f"checkout-{digest.hexdigest()}"


class OutputLog:
    def __init__(self, stream: TextIO, log: TextIO) -> None:
        self.stream = stream
        self.log = log

    def write(self, content: str) -> int:
        self.log.write(content)
        return self.stream.write(content)

    def flush(self) -> None:
        self.log.flush()
        self.stream.flush()


class Operation:
    def __init__(self, arguments: Sequence[str], root: Path) -> None:
        now = datetime.now(timezone.utc)
        self.directory = Path(tempfile.mkdtemp(prefix=f"{now:%Y%m%dT%H%M%SZ}-", dir=state_root()))
        self.record: dict[str, object] = {
            "schema_version": 1,
            "operation_id": self.directory.name,
            "arguments": list(arguments),
            "started_utc": now.isoformat(),
            "controller_version": controller_version(root),
        }

    def save(self) -> None:
        record_path = self.directory / "operation.json"
        temporary = record_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(record_path)

    def finish(self, exit_code: int) -> None:
        self.record.update(ended_utc=timestamp(), exit_code=exit_code)
        self.save()

    @contextmanager
    def capture(self) -> Iterator[None]:
        with (self.directory / "output.log").open("a", encoding="utf-8", buffering=1) as log:
            with redirect_stdout(OutputLog(sys.stdout, log)), redirect_stderr(OutputLog(sys.stderr, log)):
                print(f"Operation {self.directory.name}. Logs at {self.directory}")
                yield


@contextmanager
def controller_lock() -> Iterator[None]:
    path = state_root() / "controller.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise OSError("Another controller mutation is active on this management head") from error
        yield
