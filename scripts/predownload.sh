#!/usr/bin/env bash
# Validate pinned model and tokenizer snapshots in the mounted Hugging Face cache.
# Usage: scripts/predownload.sh [single|tpN|ppN|tpNppM|all]
# MODELS_YAML selects the matrix. MODEL_LABELS filters labels. DRY_RUN=1 lists snapshots.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/connectx_env.sh"

CONFIG="${1:-single}"
if [[ "$CONFIG" != "all" ]]; then
  read_parallelism "$CONFIG" || exit 2
  if [[ "$SINGLE_NODE_ONLY" == "1" && "$CONFIG" != "single" ]]; then
    echo "[predownload] $CONFIG requires a Ray cluster" >&2
    exit 2
  fi
fi
validate_execution_environment "model cache validation role" 0 || exit 1
acquire_resource_lock || exit 1
wait_for_resources_idle auto || exit 1

MODELS_YAML="${MODELS_YAML:-configs/models.yaml}"
PYTHON="${PYTHON:-python3}"
MODEL_LABELS="${MODEL_LABELS:-}"

# Which serving configs to cover. "all" unions every config so a shared repo is
# is validated once.
CONFIGS=("$CONFIG")
if [[ "$CONFIG" == "all" ]]; then
  if [[ "$SINGLE_NODE_ONLY" == "1" ]]; then CONFIGS=(single); fi
fi

# Collect unique repo/revision pairs (model names, plus any explicit tokenizer
# repos) in first-seen order. The kind is retained so the local check can require
# model weights while allowing a tokenizer-only repository to contain no weights.
declare -A SEEN
SPECS=()
add_spec() {
  local repo="$1" revision="$2" kind="$3" key="$1|$2"
  if [[ -z "${SEEN[$key]:-}" ]]; then
    SEEN[$key]="$kind"
    SPECS+=("$repo|$revision|$kind")
  elif [[ "$kind" == "model" ]]; then
    SEEN[$key]="model"
  fi
}
for cfg in "${CONFIGS[@]}"; do
  # exits 1 when no model requests a config; tolerate that under "all", but
  # not a malformed matrix (exit 2), which would otherwise validate nothing.
  rc=0
  entries="$("$PYTHON" "$HERE/models_for_config.py" "$MODELS_YAML" "$cfg")" || rc=$?
  if (( rc > 1 )); then
    echo "[predownload] cannot read $MODELS_YAML for $cfg" >&2
    exit 1
  fi
  [[ -z "$entries" ]] && continue
  while IFS='|' read -r label name revision maxlen gpu_util quant tok tokrev trust _max_num_seqs; do
    [[ -z "$name" ]] && continue
    if [[ -n "$MODEL_LABELS" ]]; then
      selected=0
      for wanted in $MODEL_LABELS; do
        [[ "$label" == "$wanted" ]] && selected=1
      done
      [[ "$selected" == "0" ]] && continue
    fi
    if [[ -z "$revision" ]]; then
      echo "[predownload] $label has no pinned revision in $MODELS_YAML" >&2
      exit 1
    fi
    add_spec "$name" "$revision" model
    if [[ -n "$tok" ]]; then
      if [[ -z "$tokrev" && "$tok" == "$name" ]]; then tokrev="$revision"; fi
      if [[ -z "$tokrev" ]]; then
        echo "[predownload] $label uses tokenizer $tok without tokenizer_revision" >&2
        exit 1
      fi
      add_spec "$tok" "$tokrev" tokenizer
    fi
  done <<<"$entries"
done

if [[ "${#SPECS[@]}" -eq 0 ]]; then
  echo "[predownload] no models request config '$CONFIG' in $MODELS_YAML" >&2
  exit 1
fi

echo "[predownload] ${#SPECS[@]} pinned snapshot(s) for '$CONFIG' -> $HF_CACHE"
printf '  %s\n' "${SPECS[@]}"
if [[ "${DRY_RUN:-0}" == "1" ]]; then
  echo "[predownload] DRY_RUN=1, snapshot validation skipped"
  exit 0
fi

check_hf_cache_access
check_hf_cache_access_in_image

run_env=( -e HF_HOME=/hf-cache -e HF_HUB_CACHE=/hf-cache/hub
  -e HF_MODULES_CACHE=/hf-cache/modules
  -e HF_HUB_OFFLINE=1 -e HF_HUB_DISABLE_TELEMETRY=1
  -e HF_HUB_DISABLE_SHARED_BLOBS="$HF_HUB_DISABLE_SHARED_BLOBS"
  -e HF_HUB_DISABLE_PROGRESS_BARS=1 )
check_args=()
for spec in "${SPECS[@]}"; do
  IFS='|' read -r repo revision kind <<<"$spec"
  # Upgrade a tokenizer duplicate to the stronger model check.
  kind="${SEEN["$repo|$revision"]}"
  check_args+=("$repo" "$revision" "$kind")
done
echo "[predownload] validating local pinned snapshots"
# Cache operations only need Python; do not run the serving image entrypoint
# that may initialize GPU and driver support.
docker run --rm --pull=never --network none --user "$HF_CACHE_UID:$HF_CACHE_GID" \
  --entrypoint python3 \
  -e HOME=/tmp -v "$HF_CACHE":/hf-cache \
  "${run_env[@]}" "$VLLM_IMAGE" \
  -c 'import json, sys
from pathlib import Path
from huggingface_hub import snapshot_download

errors = []
args = sys.argv[1:]
for i in range(0, len(args), 3):
    repo, revision, kind = args[i:i + 3]
    try:
        path = Path(snapshot_download(
            repo, revision=revision or None, local_files_only=True,
        ))
        if revision and path.name != revision:
            raise RuntimeError(f"resolved snapshot is {path.name}, expected {revision}")
        broken = [str(p.relative_to(path)) for p in path.rglob("*")
                  if p.is_symlink() and not p.exists()]
        repo_root = path.parents[1]
        partial = list((repo_root / "blobs").glob("*.incomplete"))
        missing = []
        if kind == "model":
            indexes = list(path.glob("*.safetensors.index.json"))
            indexes += list(path.glob("*.bin.index.json"))
            for index in indexes:
                weight_map = json.loads(index.read_text()).get("weight_map", {})
                missing.extend(name for name in set(weight_map.values())
                               if not (path / name).is_file())
            if not indexes and not (list(path.glob("*.safetensors"))
                                    or list(path.glob("*.bin"))):
                missing.append("no model weight files found")
        if broken or partial or missing:
            detail = []
            if broken: detail.append("broken links: " + ", ".join(broken[:5]))
            if partial: detail.append(f"{len(partial)} incomplete blob(s)")
            if missing: detail.append("missing weights: " + ", ".join(missing[:5]))
            raise RuntimeError("; ".join(detail))
        print(f"[predownload] OK {repo}@{revision or 'main'} -> {path}")
    except Exception as exc:
        errors.append(f"{repo}@{revision or 'main'}: {type(exc).__name__}: {exc}")
if errors:
    print("[predownload] CACHE PREFLIGHT FAILED:", file=sys.stderr)
    for error in errors:
        print("  " + error, file=sys.stderr)
    raise SystemExit(1)' "${check_args[@]}"
echo "[predownload] all pinned snapshots for '$CONFIG' are complete"
