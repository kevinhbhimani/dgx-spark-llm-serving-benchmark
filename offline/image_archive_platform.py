#!/usr/bin/env python3
"""Read the platform and digests of a single image from a Docker archive on stdin."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile
from typing import BinaryIO


DIGEST_HEX = r"[0-9a-f]{64}"
BLOB_PREFIX = "blobs/sha256/"
IMAGE_MEMBER = re.compile(rf"(?:{BLOB_PREFIX}{DIGEST_HEX}|{DIGEST_HEX}\.json)")
IMAGE_DIGEST = re.compile(rf"sha256:{DIGEST_HEX}")
MAX_METADATA_BYTES = 4 * 1024 * 1024
ARCHIVE_BUFFER_BYTES = 1024 * 1024


def _image_identity(archive_stream: BinaryIO) -> tuple[str, str, str, dict[str, object]]:
    config_path: str | None = None
    manifest_digest: str | None = None
    image_configs: dict[str, tuple[str, str, dict[str, object]]] = {}
    manifest_configs: dict[str, str] = {}
    with tarfile.open(fileobj=archive_stream, mode="r|", bufsize=ARCHIVE_BUFFER_BYTES) as archive:
        for member in archive:
            name = member.name.removeprefix("./")
            is_manifest = name == "manifest.json"
            is_index = name == "index.json"
            if not member.isfile() or member.size > MAX_METADATA_BYTES:
                continue
            if not (is_manifest or is_index or IMAGE_MEMBER.fullmatch(name)):
                continue
            metadata_file = archive.extractfile(member)
            if metadata_file is None:
                raise ValueError(f"cannot read Docker archive member {name!r}")
            with metadata_file:
                contents = metadata_file.read()
            try:
                metadata: object = json.loads(contents)
            except (UnicodeDecodeError, json.JSONDecodeError):
                if is_manifest or is_index:
                    raise ValueError(f"invalid Docker archive {name}") from None
                continue
            if is_manifest:
                if config_path is not None or not isinstance(metadata, list) or len(metadata) != 1 \
                        or not isinstance(metadata[0], dict):
                    raise ValueError("Docker archive must contain a single image manifest entry")
                config: object = metadata[0].get("Config")
                if not isinstance(config, str) or not IMAGE_MEMBER.fullmatch(config.removeprefix("./")):
                    raise ValueError("invalid image config path in Docker archive manifest")
                config_path = config.removeprefix("./")
            elif is_index:
                manifests: object = metadata.get("manifests") if isinstance(metadata, dict) else None
                if manifest_digest is not None or not isinstance(manifests, list) or len(manifests) != 1 \
                        or not isinstance(manifests[0], dict):
                    raise ValueError("Docker archive must contain a single OCI index entry")
                digest: object = manifests[0].get("digest")
                if not isinstance(digest, str) or not IMAGE_DIGEST.fullmatch(digest):
                    raise ValueError("invalid image manifest digest in Docker archive index")
                manifest_digest = digest
            elif isinstance(metadata, dict):
                blob_digest = f"sha256:{hashlib.sha256(contents).hexdigest()}"
                operating_system: object = metadata.get("os")
                architecture: object = metadata.get("architecture")
                if isinstance(operating_system, str) and isinstance(architecture, str):
                    image_configs[name] = (f"{operating_system}/{architecture}", blob_digest, metadata)
                config_descriptor: object = metadata.get("config")
                if name == BLOB_PREFIX + blob_digest.removeprefix("sha256:") and isinstance(config_descriptor, dict):
                    referenced_config: object = config_descriptor.get("digest")
                    if isinstance(referenced_config, str):
                        manifest_configs[blob_digest] = referenced_config

    # Drain tar padding so the decompressor can finish and check its input.
    while archive_stream.read(ARCHIVE_BUFFER_BYTES):
        pass
    if config_path is None or config_path not in image_configs:
        raise ValueError("Docker archive is missing an image config with platform metadata")
    platform, config_digest, config = image_configs[config_path]
    if config_path.removeprefix(BLOB_PREFIX).removesuffix(".json") != config_digest.removeprefix("sha256:"):
        raise ValueError("Docker archive image config digest differs from its filename")
    if manifest_digest is not None and manifest_configs.get(manifest_digest) != config_digest:
        raise ValueError("Docker archive OCI manifest does not identify the image config")
    return platform, config_digest, manifest_digest or "", config


def image_identity(archive_stream: BinaryIO) -> tuple[str, str, str]:
    platform, config_digest, manifest_digest, _ = _image_identity(archive_stream)
    return platform, config_digest, manifest_digest


def image_fingerprint(config: dict[str, object], config_digest: str) -> str:
    rootfs = config.get("rootfs")
    settings = config.get("config")
    if not isinstance(rootfs, dict) or not isinstance(settings, dict):
        return ""
    sys.path.append(str(Path(__file__).resolve().parent.parent / "scripts"))
    from ray_image_fingerprint import runtime_fingerprint

    return runtime_fingerprint({
        "Id": config_digest, "Os": config.get("os"), "Architecture": config.get("architecture"),
        "RootFS": {"Layers": rootfs.get("diff_ids"), "Type": rootfs.get("type")},
        "Config": settings,
    }, config_digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fingerprint", action="store_true")
    arguments = parser.parse_args()
    try:
        if arguments.fingerprint:
            platform, config_digest, manifest_digest, config = _image_identity(sys.stdin.buffer)
            print(platform, config_digest, manifest_digest, image_fingerprint(config, config_digest), sep="|")
        else:
            print(*image_identity(sys.stdin.buffer))
    except (ValueError, tarfile.TarError, OSError) as error:
        sys.exit(f"[offline] cannot verify image archive: {error}")
