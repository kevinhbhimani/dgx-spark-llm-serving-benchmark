#!/usr/bin/env bash
# Install a generated offline bundle on a compatible target system.
set -euo pipefail

BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$BUNDLE_DIR"

if [[ -e .offline-bundle-update ]]; then
  echo '[offline] Interrupted bundle update. Apply the same patch again before installing.' >&2
  exit 1
fi

command -v docker >/dev/null 2>&1 || { echo "[offline] docker is required" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "[offline] python3 is required" >&2; exit 1; }
command -v tar >/dev/null 2>&1 || { echo "[offline] tar is required" >&2; exit 1; }
command -v sha256sum >/dev/null 2>&1 || { echo "[offline] sha256sum is required" >&2; exit 1; }
if [[ ! -f SHA256SUMS ]]; then
  printf '[offline] SHA256SUMS is missing from %s\n' "$BUNDLE_DIR" >&2
  echo '[offline] Copy the complete output of build_bundle.sh and run its install_offline.sh.' >&2
  exit 1
fi
[[ -f BUNDLE_INFO ]] || { echo "[offline] BUNDLE_INFO is missing" >&2; exit 1; }

echo "[offline] verifying checksums"
sha256sum -c SHA256SUMS

if grep -Eq '^[0-9a-f]{64}  (\./)?cluster-release\.pyz$' SHA256SUMS; then
  bundle_identity="$(sha256sum SHA256SUMS)"
  exec python3 "$BUNDLE_DIR/cluster-release.pyz" install \
    --source="${SRC_DIR:-$HOME/dgx-spark-llm-serving-benchmark}" \
    --artifact="$BUNDLE_DIR" --identity="${bundle_identity%% *}" \
    --container="${VLLM_CONTAINER:-vllm-spark}"
fi

bundle_format=""
derived_image=""
derived_config_digest=""
derived_manifest_digest=""
target_platform=""
target_arch=""
target_python=""
requirements_file=""
requirements_sha256=""
image_archive=""
source_archive=""
model_cache_archive=""
ray_version=""
while IFS='=' read -r field value || [[ -n "$field$value" ]]; do
  case "$field" in
    bundle_format) bundle_format="$value" ;;
    derived_image) derived_image="$value" ;;
    derived_config_digest) derived_config_digest="$value" ;;
    derived_manifest_digest) derived_manifest_digest="$value" ;;
    target_platform) target_platform="$value" ;;
    target_arch) target_arch="$value" ;;
    target_python) target_python="$value" ;;
    requirements_file) requirements_file="$value" ;;
    requirements_sha256) requirements_sha256="$value" ;;
    image_archive) image_archive="$value" ;;
    source_archive) source_archive="$value" ;;
    model_cache_archive) model_cache_archive="$value" ;;
    ray_version) ray_version="$value" ;;
    base_image|base_image_id|built_utc) ;;
    *) echo "[offline] unknown BUNDLE_INFO field: $field" >&2; exit 1 ;;
  esac
done < BUNDLE_INFO

if [[ "$bundle_format" != 2 ]]; then
  echo "[offline] unsupported bundle format: $bundle_format" >&2
  exit 1
fi
for required_field in derived_image target_platform target_arch target_python requirements_file \
    requirements_sha256 image_archive source_archive model_cache_archive ray_version; do
  if [[ -z "${!required_field}" ]]; then
    echo "[offline] BUNDLE_INFO is missing $required_field" >&2
    exit 1
  fi
done

case "$target_platform" in
  linux/arm64)
    EXPECTED_ARCH=aarch64
    EXPECTED_IMAGE_ARCH=arm64
    ;;
  linux/amd64)
    EXPECTED_ARCH=x86_64
    EXPECTED_IMAGE_ARCH=amd64
    ;;
  *) echo "[offline] unsupported bundle platform: $target_platform" >&2; exit 1 ;;
esac
if [[ "$target_arch" != "$EXPECTED_ARCH" ]]; then
  echo "[offline] target_arch does not match target_platform" >&2
  exit 1
fi
if [[ ! "$derived_image" =~ ^[A-Za-z0-9][A-Za-z0-9._:/@-]*$ ]]; then
  echo "[offline] invalid image name in BUNDLE_INFO" >&2
  exit 1
fi
IMAGE_DIGEST_PATTERN='^sha256:[0-9a-f]{64}$'
if [[ -n "$derived_config_digest" && ! "$derived_config_digest" =~ $IMAGE_DIGEST_PATTERN ]]; then
  echo "[offline] invalid derived_config_digest in BUNDLE_INFO" >&2
  exit 1
fi
if [[ -n "$derived_manifest_digest" ]] \
    && [[ ! "$derived_manifest_digest" =~ $IMAGE_DIGEST_PATTERN || -z "$derived_config_digest" ]]; then
  echo "[offline] invalid derived_manifest_digest or missing derived_config_digest in BUNDLE_INFO" >&2
  exit 1
fi
if [[ ! "$ray_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "[offline] invalid Ray version in BUNDLE_INFO" >&2
  exit 1
fi
if [[ ! "$target_python" =~ ^[0-9]+\.[0-9]+$ ]]; then
  echo "[offline] invalid Python version in BUNDLE_INFO" >&2
  exit 1
fi
if [[ "$requirements_file" != requirements.lock ]]; then
  echo "[offline] unsupported requirements file in BUNDLE_INFO" >&2
  exit 1
fi
if [[ ! "$requirements_sha256" =~ ^[0-9a-f]{64}$ ]]; then
  echo "[offline] invalid requirements hash in BUNDLE_INFO" >&2
  exit 1
fi
if [[ "$image_archive" != vllm-ray-image.tar.zst && "$image_archive" != vllm-ray-image.tar.gz ]]; then
  echo "[offline] invalid image archive name in BUNDLE_INFO" >&2
  exit 1
fi
if [[ "$source_archive" != dgx-spark-benchmark-src.tar.gz ]]; then
  echo "[offline] invalid source archive name in BUNDLE_INFO" >&2
  exit 1
fi
if [[ "$model_cache_archive" != none && "$model_cache_archive" != model-cache.tar ]]; then
  echo "[offline] invalid model cache archive name in BUNDLE_INFO" >&2
  exit 1
fi

case "$(uname -m)" in
  aarch64|arm64) HOST_ARCH=aarch64 ;;
  x86_64|amd64) HOST_ARCH=x86_64 ;;
  *) echo "[offline] unsupported host architecture: $(uname -m)" >&2; exit 1 ;;
esac
if [[ "$HOST_ARCH" != "$target_arch" ]]; then
  echo "[offline] bundle targets $target_arch, host is $HOST_ARCH" >&2
  exit 1
fi
HOST_PYTHON="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [[ "$HOST_PYTHON" != "$target_python" ]]; then
  echo "[offline] bundle targets Python $target_python, host Python is $HOST_PYTHON" >&2
  exit 1
fi

echo "[offline] loading $derived_image"
case "$image_archive" in
  *.zst)
    command -v zstd >/dev/null 2>&1 || { echo "[offline] zstd required for $image_archive" >&2; exit 1; }
    zstd -dc "$image_archive" | docker load
    ;;
  *.gz)
    command -v gzip >/dev/null 2>&1 || { echo "[offline] gzip is required for $image_archive" >&2; exit 1; }
    gzip -dc "$image_archive" | docker load
    ;;
esac
IMAGE_ARCH="$(docker image inspect --format '{{.Architecture}}' "$derived_image")"
if [[ "$IMAGE_ARCH" != "$EXPECTED_IMAGE_ARCH" ]]; then
  echo "[offline] loaded image architecture is $IMAGE_ARCH, expected $EXPECTED_IMAGE_ARCH" >&2
  exit 1
fi
IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$derived_image")"
if [[ ! "$IMAGE_ID" =~ $IMAGE_DIGEST_PATTERN ]]; then
  echo "[offline] loaded image has an invalid local image ID: $IMAGE_ID" >&2
  exit 1
fi
if [[ -n "$derived_config_digest" && "$IMAGE_ID" != "$derived_config_digest" ]]; then
  if [[ -z "$derived_manifest_digest" ]]; then
    echo "[offline] legacy archive has no OCI manifest digest for local image ID $IMAGE_ID" >&2
  elif [[ "$IMAGE_ID" != "$derived_manifest_digest" ]]; then
    echo "[offline] $derived_image resolves to $IMAGE_ID after loading $image_archive" >&2
    echo "[offline] expected bundle image ID $derived_config_digest or $derived_manifest_digest" >&2
    exit 1
  fi
fi

SRC_DIR="${SRC_DIR:-$HOME/dgx-spark-llm-serving-benchmark}"
mkdir -p "$SRC_DIR"
SRC_DIR="$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "$SRC_DIR")"
if [[ "$SRC_DIR" == / ]]; then
  echo "[offline] SRC_DIR cannot be /" >&2
  exit 1
fi
echo "[offline] extracting source to $SRC_DIR"
tar --no-same-owner -xzf "$source_archive" -C "$SRC_DIR"
if [[ ! -f "$SRC_DIR/$requirements_file" ]]; then
  echo "[offline] $requirements_file is missing from the source archive" >&2
  exit 1
fi
SOURCE_REQUIREMENTS_SHA256="$(sha256sum "$SRC_DIR/$requirements_file" | awk '{print $1}')"
if [[ "$SOURCE_REQUIREMENTS_SHA256" != "$requirements_sha256" ]]; then
  echo "[offline] $requirements_file hash differs from BUNDLE_INFO" >&2
  exit 1
fi
[[ -d "$BUNDLE_DIR/wheels" ]] || { echo "[offline] wheels/ missing from the bundle" >&2; exit 1; }

if [[ "$model_cache_archive" != none ]]; then
  HF_CACHE="${HF_CACHE:-$HOME/.cache/huggingface}"
  HF_CACHE="$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "$HF_CACHE")"
  mkdir -p "$HF_CACHE"
  echo "[offline] extracting model cache to $HF_CACHE"
  tar --no-same-owner -xf "$model_cache_archive" -C "$HF_CACHE"
else
  echo "[offline] this bundle has no model weights"
fi

echo "[offline] creating client virtual environment"
python3 -m venv "$SRC_DIR/.venv"
PYTHONNOUSERSITE=1 PIP_NO_INDEX=1 "$SRC_DIR/.venv/bin/pip" install \
  --no-index --find-links "$BUNDLE_DIR/wheels" \
  -r "$SRC_DIR/$requirements_file"

RUNTIME_ENV_FILE="$SRC_DIR/.offline-runtime.env"
RUNTIME_ENV_TEMP="$(mktemp "$RUNTIME_ENV_FILE.XXXXXX")"
trap 'rm -f "$RUNTIME_ENV_TEMP"' EXIT
printf 'export VLLM_IMAGE=%q\nexport RAY_VERSION=%q\n' "$IMAGE_ID" "$ray_version" > "$RUNTIME_ENV_TEMP"
if [[ "$model_cache_archive" != none ]]; then
  printf 'export HF_CACHE=%q\n' "$HF_CACHE" >> "$RUNTIME_ENV_TEMP"
fi
mv -f -- "$RUNTIME_ENV_TEMP" "$RUNTIME_ENV_FILE"
trap - EXIT

source "$SRC_DIR/scripts/activate.sh"

echo "[offline] validating activated client environment"
"$PYTHON" "$SRC_DIR/scripts/check_environment.py" \
  --manifest "$SRC_DIR/.offline-client-environment.json"
if [[ -f "$BUNDLE_DIR/source_release.py" && -f "$BUNDLE_DIR/SOURCE_RELEASE.json" ]]; then
  python3 "$BUNDLE_DIR/source_release.py" register --bundle "$BUNDLE_DIR" --source "$SRC_DIR"
fi

cat <<EOF

[offline] image loaded: $derived_image ($IMAGE_ID)
[offline] source extracted: $SRC_DIR
[offline] client environment validated
[offline] per-node runtime defaults saved: $RUNTIME_ENV_FILE
[offline] client virtual environment and benchmark settings activated for installation

Benchmark scripts load this machine's verified image ID and Ray version automatically.
Local Docker image IDs can differ between machines and Docker stores.
Keep .offline-runtime.env on this machine; do not copy its image ID to other nodes.
Exported variables and .env or ENV_FILE settings override the installed defaults.
Remove stale VLLM_IMAGE overrides to use this machine's installed image.

Run scripts from this machine's installed source directory:
  cd "$SRC_DIR"
In each new terminal, activate the client and all benchmark settings with:
  source "$SRC_DIR/scripts/activate.sh"
The installer activates its own process; it cannot change the invoking terminal's environment.
EOF
