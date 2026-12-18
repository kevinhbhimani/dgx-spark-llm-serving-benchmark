#!/usr/bin/env bash
# Operator entry point for model cache cleanup.
# Selects repos from MODELS_YAML and runs the container-side Python implementation.
#
#   MODEL_LABELS="qwen3.6-27b" scripts/purge_model_cache.sh
#   DRY_RUN=1 MODEL_LABELS="qwen3.6-27b qwen3.6-27b-fp8" scripts/purge_model_cache.sh
#
# For each selected label this removes its model repo (and an explicit
# tokenizer repo), except repos that some label NOT selected still references,
# so a later model retains a shared snapshot. Campaigns use this script to
# remove completed models from the local cache and clear the compile cache.
# The archive is never mounted into the purge container. A node that is still
# serving refuses the purge.
#
# The deletion runs as root inside the Ray head container (the cache is written
# by containers); the worker side is a Ray task pinned to the worker node.
# Without a running Ray cluster only the head cache is purged, through a
# throwaway container.
#
# Env: MODEL_LABELS (optional; selects pinned model snapshots), MODELS_YAML, PYTHON,
#      PURGE_WORKER (1 also purges the worker; default 1 when Ray is up),
#      PURGE_COMPILE_CACHE (1 also clears vLLM's torch.compile cache, default 0),
#      PURGE_WEIGHTS (0 retains model snapshots and disables garbage pruning, default 1),
#      PURGE_CACHE_GARBAGE (prunes detached revisions, incomplete files, and
#                           unreferenced shared blobs; default 1, set to 0 to
#                           pass --no-prune-cache-garbage),
#      DRY_RUN=1 (report what would be deleted).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/connectx_env.sh"

MODELS_YAML="${MODELS_YAML:-configs/default/models.yaml}"
PYTHON="${PYTHON:-python3}"
MODEL_LABELS="${MODEL_LABELS:-}"
DRY_RUN="${DRY_RUN:-0}"
PURGE_COMPILE_CACHE="${PURGE_COMPILE_CACHE:-0}"
PURGE_WEIGHTS="${PURGE_WEIGHTS:-1}"
PURGE_CACHE_GARBAGE="${PURGE_CACHE_GARBAGE:-1}"

if [[ -n "${HF_ARCHIVE:-}" ]]; then
  if [[ "$HF_ARCHIVE" != /* || ! -d "$HF_ARCHIVE" ]]; then
    echo "[purge] HF_ARCHIVE must be an absolute existing archive directory" >&2
    exit 2
  fi
  hf_archive_path="$(realpath -e -- "$HF_ARCHIVE")" || exit 2
  hf_cache_path="$(realpath -m -- "$HF_CACHE")" || exit 2
  if [[ "$hf_archive_path" == "/" || "$hf_cache_path" == "/" \
      || "$hf_archive_path" == "$hf_cache_path" \
      || "$hf_archive_path" == "$hf_cache_path/"* \
      || "$hf_cache_path" == "$hf_archive_path/"* ]]; then
    echo "[purge] HF_CACHE overlaps HF_ARCHIVE; refusing to remove archive files" >&2
    exit 2
  fi
fi

for flag_name in DRY_RUN PURGE_COMPILE_CACHE PURGE_WEIGHTS PURGE_CACHE_GARBAGE; do
  [[ "${!flag_name}" == "0" || "${!flag_name}" == "1" ]] || {
    echo "[purge] $flag_name must be 0 or 1" >&2; exit 2; }
done
if [[ "$PURGE_WEIGHTS" == "0" ]]; then
  PURGE_CACHE_GARBAGE=0
fi
if [[ "$SINGLE_NODE_ONLY" == "1" ]]; then
  if [[ "${PURGE_WORKER:-0}" == "1" ]]; then
    echo "[purge] PURGE_WORKER=1 is invalid with SINGLE_NODE_ONLY=1" >&2
    exit 2
  fi
  PURGE_WORKER=0
else
  validate_execution_environment "model cache cleanup role" 0 || exit 1
fi
acquire_resource_lock || exit 1
if [[ -z "${MODEL_LABELS// /}" && "$PURGE_CACHE_GARBAGE" != "1" && "$PURGE_COMPILE_CACHE" != "1" ]]; then
  echo "[purge] set MODEL_LABELS when PURGE_CACHE_GARBAGE=0" >&2
  exit 2
fi

# Command substitution (not process substitution) so an unknown label fails
# the script instead of reading as "nothing to purge".
if ! repo_text="$("$PYTHON" - "$MODELS_YAML" $MODEL_LABELS <<'PY'
import sys
import yaml

path, wanted = sys.argv[1], set(sys.argv[2:])
models = (yaml.safe_load(open(path)) or {}).get("models") or []
unknown = wanted - {m.get("label") for m in models}
if unknown:
    raise SystemExit(f"[purge] unknown label(s) in {path}: {' '.join(sorted(unknown))}")

def repos(entry):
    names = [entry["name"]]
    if entry.get("tokenizer"):
        names.append(entry["tokenizer"])
    return names

keep = {r for m in models if m.get("label") not in wanted for r in repos(m)}
selected = []
for m in models:
    if m.get("label") in wanted:
        selected += [r for r in repos(m) if r not in keep and r not in selected]
print("\n".join(selected))
PY
)"; then
  exit 2
fi
if [[ "$PURGE_WEIGHTS" == "0" ]]; then repo_text=""; fi
if [[ -z "$repo_text" && "$PURGE_CACHE_GARBAGE" != "1" && "$PURGE_COMPILE_CACHE" != "1" ]]; then
  echo "[purge] nothing to purge: every repo of '$MODEL_LABELS' is still used elsewhere"
  exit 0
fi
REPOS=()
if [[ -n "$repo_text" ]]; then mapfile -t REPOS <<<"$repo_text"; fi

ray_up=0
if [[ "$SINGLE_NODE_ONLY" != "1" ]]; then
  if docker exec "$VLLM_CONTAINER" ray status 2>/dev/null | grep -q "Active"; then
    ray_up=1
  fi
fi
PURGE_WORKER="${PURGE_WORKER:-$ray_up}"
args=()
[[ "$DRY_RUN" == "1" ]] && args+=(--dry-run)
[[ "$PURGE_COMPILE_CACHE" == "1" ]] && args+=(--compile-cache)
[[ "$PURGE_CACHE_GARBAGE" == "0" ]] && args+=(--no-prune-cache-garbage)
if [[ "$PURGE_WORKER" == "1" ]]; then
  if [[ "$ray_up" != "1" ]]; then
    echo "[purge] PURGE_WORKER=1 needs the Ray cluster; start it or set PURGE_WORKER=0" >&2
    exit 1
  fi
  runtime_facts="$(collect_ray_runtime "${RAY_CLUSTER_NODE_COUNT:-0}")" || exit 1
  load_ray_runtime "$runtime_facts" || exit 1
  for worker_ip in $RAY_WORKER_IPS; do
    args+=(--worker "$worker_ip")
  done
fi

worker_scope=auto
[[ "$SINGLE_NODE_ONLY" == "1" ]] && worker_scope=none
if [[ "$PURGE_WORKER" == "1" ]]; then
  wait_for_resources_idle auto || exit 1
else
  wait_for_resources_idle "$worker_scope" || exit 1
fi

echo "[purge] ${#REPOS[@]} repo(s) for '${MODEL_LABELS:-none}'" \
     "(worker: $([[ "$PURGE_WORKER" == "1" ]] && echo "${RAY_WORKER_IPS:-none}" || echo no))"
if [[ "$ray_up" == "1" ]]; then
  validate_execution_environment "model cache cleanup role" 0 || exit 1
  docker cp "$HERE/purge_model_cache_container.py" \
    "$VLLM_CONTAINER":/tmp/purge_model_cache_container.py
  docker exec -e HF_HOME=/hf-cache -e HF_HUB_CACHE=/hf-cache/hub \
    -e HF_MODULES_CACHE=/hf-cache/modules \
    -e HF_HUB_DISABLE_SHARED_BLOBS="$HF_HUB_DISABLE_SHARED_BLOBS" \
    "$VLLM_CONTAINER" \
    python3 -u /tmp/purge_model_cache_container.py "${args[@]}" "${REPOS[@]}"
else
  validate_execution_environment "model cache cleanup role" 0 || exit 1
  docker run --rm --pull=never --network none -i -e HF_HOME=/hf-cache -e HF_HUB_CACHE=/hf-cache/hub \
    -e HF_MODULES_CACHE=/hf-cache/modules \
    -e HF_HUB_DISABLE_SHARED_BLOBS="$HF_HUB_DISABLE_SHARED_BLOBS" \
    -v "$HF_CACHE":/hf-cache "$VLLM_IMAGE" \
    python3 -u - "${args[@]}" "${REPOS[@]}" \
      < "$HERE/purge_model_cache_container.py"
fi
