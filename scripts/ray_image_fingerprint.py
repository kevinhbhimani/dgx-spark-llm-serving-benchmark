"""Hash the platform, filesystem layers, and runtime config of a local Docker image."""

import hashlib
import json
import re
import sys


IMAGE_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")


def runtime_fingerprint(image: object, expected_image_id: str) -> str:
    if not isinstance(image, dict) or image.get("Id") != expected_image_id:
        raise ValueError("Docker inspection returned an unexpected image ID")
    platform = [image.get("Os"), image.get("Architecture")]
    if any(not isinstance(field, str) or not field for field in platform):
        raise ValueError("Docker image has no OS or architecture")
    rootfs = image.get("RootFS")
    layers = rootfs.get("Layers") if isinstance(rootfs, dict) and rootfs.get("Type") == "layers" else None
    if not isinstance(layers, list) or not layers or any(
        not isinstance(layer, str) or not IMAGE_ID_PATTERN.fullmatch(layer) for layer in layers
    ):
        raise ValueError("Docker image has no valid filesystem layer digests")
    config = image.get("Config")
    if not isinstance(config, dict):
        raise ValueError("Docker image has no runtime config")
    # Docker stores can omit unset fields or return empty values for the same fields.
    runtime_config = {
        key: value for key, value in config.items() if value is not False and value not in (None, "", [], {})
    }
    metadata = {"platform": platform, "layers": layers, "config": runtime_config}
    canonical = json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"


if __name__ == "__main__":
    if len(sys.argv) != 2 or not IMAGE_ID_PATTERN.fullmatch(sys.argv[1]):
        sys.exit("usage: ray_image_fingerprint.py IMAGE_ID < docker-image-inspect.json")
    try:
        print(runtime_fingerprint(json.load(sys.stdin), sys.argv[1]))
    except ValueError as error:
        sys.exit(f"[ray] cannot verify local image contents: {error}")
