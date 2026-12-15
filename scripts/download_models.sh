#!/usr/bin/env bash
# Usage: HF_ARCHIVE=/absolute/cache/path scripts/download_models.sh MODELS_YAML
set -euo pipefail

script_directory="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repository_root="$(dirname "$script_directory")"
if (( $# != 1 )); then
  printf 'Usage: HF_ARCHIVE=/absolute/cache/path %s MODELS_YAML\n' "$0" >&2
  exit 2
fi
if [[ "${HF_ARCHIVE:-}" != /* || ! -d "$HF_ARCHIVE" || ! -w "$HF_ARCHIVE" ]]; then
  printf 'HF_ARCHIVE must be an absolute path to an existing writable directory.\n' >&2
  exit 2
fi

if [[ -x "$repository_root/.venv/bin/python" && -x "$repository_root/.venv/bin/hf" ]]; then
  export PATH="$repository_root/.venv/bin:$PATH"
fi
model_matrix="$1"
if [[ ! -f "$model_matrix" || ! -r "$model_matrix" ]]; then
  printf 'Cannot read model manifest: %s\n' "$model_matrix" >&2
  exit 2
fi
python_command="${PYTHON:-python3}"
huggingface_command="${HF_CLI:-hf}"
cache_directory="$HF_ARCHIVE/hub"
entries="$("$python_command" "$script_directory/models_for_config.py" "$model_matrix" all)"

declare -A seen_snapshots=()
declare -a repositories=() revisions=()
add_snapshot() {
  local repository="$1" revision="$2" label="$3" snapshot_key="$1@$2"
  if [[ ! "$repository" =~ ^[[:alnum:]_][[:alnum:]_.-]*(/[[:alnum:]_][[:alnum:]_.-]*)?$ ||
        ! "$revision" =~ ^[a-f0-9]{40}$ ]]; then
    printf '%s requires a Hugging Face model ID and a full commit SHA.\n' "$label" >&2
    exit 2
  fi
  if [[ -z "${seen_snapshots[$snapshot_key]:-}" ]]; then
    seen_snapshots["$snapshot_key"]=1
    repositories+=("$repository")
    revisions+=("$revision")
  fi
}

# Validate the entire manifest before starting the first transfer.
while IFS='|' read -r label repository revision _max_length _gpu_util _quantization tokenizer tokenizer_revision _remaining; do
  add_snapshot "$repository" "$revision" "$label"
  if [[ -n "$tokenizer" ]]; then
    if [[ -z "$tokenizer_revision" && "$tokenizer" == "$repository" ]]; then
      tokenizer_revision="$revision"
    fi
    add_snapshot "$tokenizer" "$tokenizer_revision" "$label tokenizer"
  fi
done <<< "$entries"

for index in "${!repositories[@]}"; do
  printf '[download] %s@%s -> %s\n' "${repositories[index]}" "${revisions[index]}" "$cache_directory"
  "$huggingface_command" download "${repositories[index]}" \
    --revision "${revisions[index]}" --cache-dir "$cache_directory"
done
