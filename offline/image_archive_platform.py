#!/usr/bin/env python3
"""Read the platform of a single image from a Docker archive on stdin."""

import json
import re
import sys
import tarfile
from typing import BinaryIO


CONFIG_MEMBER = re.compile(r"(?:blobs/sha256/[0-9a-f]{64}|[0-9a-f]{64}\.json)")
MAX_METADATA_BYTES = 4 * 1024 * 1024
ARCHIVE_BUFFER_BYTES = 1024 * 1024


def image_platform(archive_stream: BinaryIO) -> str:
    config_path: str | None = None
    platforms: dict[str, str] = {}
    with tarfile.open(fileobj=archive_stream, mode="r|", bufsize=ARCHIVE_BUFFER_BYTES) as archive:
        for member in archive:
            name = member.name.removeprefix("./")
            is_manifest = name == "manifest.json"
            if not member.isfile() or member.size > MAX_METADATA_BYTES:
                continue
            if not is_manifest and not CONFIG_MEMBER.fullmatch(name):
                continue
            metadata_file = archive.extractfile(member)
            if metadata_file is None:
                raise ValueError(f"cannot read Docker archive member {name!r}")
            with metadata_file:
                try:
                    metadata: object = json.load(metadata_file)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    if is_manifest:
                        raise ValueError("invalid Docker archive manifest") from None
                    continue
            if is_manifest:
                if config_path is not None or not isinstance(metadata, list) or len(metadata) != 1 \
                        or not isinstance(metadata[0], dict):
                    raise ValueError("Docker archive must contain a single image manifest entry")
                config: object = metadata[0].get("Config")
                if not isinstance(config, str) or not CONFIG_MEMBER.fullmatch(config.removeprefix("./")):
                    raise ValueError("invalid image config path in Docker archive manifest")
                config_path = config.removeprefix("./")
            elif isinstance(metadata, dict):
                operating_system: object = metadata.get("os")
                architecture: object = metadata.get("architecture")
                if isinstance(operating_system, str) and isinstance(architecture, str):
                    platforms[name] = f"{operating_system}/{architecture}"

    # Drain tar padding so the decompressor can finish and check its input.
    while archive_stream.read(ARCHIVE_BUFFER_BYTES):
        pass
    if config_path is None or config_path not in platforms:
        raise ValueError("Docker archive is missing an image config with platform metadata")
    return platforms[config_path]


if __name__ == "__main__":
    try:
        print(image_platform(sys.stdin.buffer))
    except (ValueError, tarfile.TarError, OSError) as error:
        sys.exit(f"[offline] cannot verify image archive: {error}")
