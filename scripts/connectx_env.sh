#!/usr/bin/env bash
# Shared Ray, network, and container settings.
# Source from other scripts: source scripts/connectx_env.sh

CONNECTX_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONNECTX_REPO_ROOT="$(cd "$CONNECTX_SCRIPT_DIR/.." && pwd)"
source "$CONNECTX_SCRIPT_DIR/load_env.sh" || return $? 2>/dev/null || exit $?
if [[ "${DROP_CACHES:-0}" != "0" ]]; then
  echo "[memory] DROP_CACHES is unsupported; unset it or set it to 0. Launch preflights reclaim clean HF file pages without elevated access." >&2
  return 2 2>/dev/null || exit 2
fi
resolve_single_node_mode || return $? 2>/dev/null || exit $?

MODEL_MEMORY_FAILURE_STATUS=4
has_model_memory_error() {
  grep -iE \
    -e 'MEMORY PREFLIGHT FAILED:|out of memory|OutOfMemoryError|CUDA error: memory allocation' \
    -e 'No available memory for the cache blocks|Free memory on device .*less than desired GPU memory utilization|killed due to the node running low on memory' \
    >/dev/null
}

LOCAL_HOSTNAME="$(hostname -s | tr '[:upper:]' '[:lower:]')"
SOLO_LOOPBACK_ADDRESS=127.0.0.1
LOCAL_IP="${RAY_NODE_IP:-$SOLO_LOOPBACK_ADDRESS}"
export LOCAL_HOSTNAME SOLO_LOOPBACK_ADDRESS LOCAL_IP
if [[ "$SINGLE_NODE_ONLY" == "1" ]]; then
  LOCAL_IP="$SOLO_LOOPBACK_ADDRESS"
  unset HEAD_IP WORKER_IP RAY_WORKER_IPS RAY_CLUSTER_NODE_COUNT CLUSTER_CONFIG
  unset CX_IFACE VLLM_HOST_IP NCCL_SOCKET_IFNAME GLOO_SOCKET_IFNAME
  unset NCCL_IB_DISABLE NCCL_IB_HCA NCCL_IB_GID_INDEX NCCL_NET_PLUGIN NCCL_DEBUG NCCL_DEBUG_SUBSYS
else
  export CX_IFACE="${CX_IFACE:-}"
  export NCCL_SOCKET_IFNAME="${NCCL_SOCKET_IFNAME:-$CX_IFACE}"
  export GLOO_SOCKET_IFNAME="${GLOO_SOCKET_IFNAME:-$CX_IFACE}"
  export NCCL_IB_DISABLE="${NCCL_IB_DISABLE:-0}"
  export NCCL_DEBUG="${NCCL_DEBUG:-INFO}"
  export NCCL_DEBUG_SUBSYS="${NCCL_DEBUG_SUBSYS:-INIT,NET}"
  export NCCL_IB_HCA="${NCCL_IB_HCA:-}"
  export NCCL_NET_PLUGIN="${NCCL_NET_PLUGIN:-}"
  export NCCL_IB_GID_INDEX="${NCCL_IB_GID_INDEX:-}"
fi

read_parallelism() {
  local sizes
  sizes="$(python3 "$CONNECTX_REPO_ROOT/bench/parallelism.py" "$1")" || return 2
  read -r TENSOR_PARALLEL_SIZE PIPELINE_PARALLEL_SIZE PARALLEL_NODE_COUNT <<<"$sizes"
}

# shellcheck source=runtime_defaults.sh
source "$CONNECTX_SCRIPT_DIR/runtime_defaults.sh"
export VLLM_CONTAINER="${VLLM_CONTAINER:-vllm-spark}"
if [[ "$SINGLE_NODE_ONLY" == "1" && "${CONNECTX_SOLO_CONTAINER_INITIALIZED:-0}" != "1" ]]; then
  if [[ "$VLLM_CONTAINER" != *-solo ]]; then
    VLLM_CONTAINER="${VLLM_CONTAINER}-solo"
  fi
  export VLLM_CONTAINER
  export CONNECTX_SOLO_CONTAINER_INITIALIZED=1
fi
set_host_hf_cache_paths() {
  local cache_root="$1"
  export HF_HOME="$cache_root"
  export HF_HUB_CACHE="${cache_root%/}/hub"
  export HF_MODULES_CACHE="${cache_root%/}/modules"
}

# Only an exported HF_CACHE asserts a Ray mount. HF_HOME carries the fallback to child processes.
if [[ -z "${HF_CACHE:-}" ]]; then
  HF_CACHE="$HOME/.cache/huggingface-$UID"
  export -n HF_CACHE
fi
set_host_hf_cache_paths "$HF_CACHE"
export HF_CACHE_UID="$(id -u)"
export HF_CACHE_GID="$(id -g)"
# Match the repo-local blob layout used by cache mirroring.
export HF_HUB_DISABLE_SHARED_BLOBS=1
export CONTAINER_DNS="${CONTAINER_DNS-}"

check_hf_cache_separation() {
  local archive_path cache_path hub_path
  [[ -n "${HF_ARCHIVE:-}" ]] || return 0
  if [[ "$HF_ARCHIVE" != /* || ! -d "$HF_ARCHIVE" ]]; then
    echo "[cache] HF_ARCHIVE must be an absolute existing archive directory" >&2
    return 2
  fi
  archive_path="$(realpath -e -- "$HF_ARCHIVE")" || return 2
  cache_path="$(realpath -m -- "$HF_CACHE")" || return 2
  hub_path="$(realpath -m -- "$cache_path/hub")" || return 2
  if [[ "$archive_path" == / || "$cache_path" == / || "$archive_path" -ef "$cache_path" \
      || "$archive_path" == "$cache_path/"* || "$cache_path" == "$archive_path/"* \
      || "$cache_path/hub" -ef "$archive_path/hub" ]]; then
    echo "[cache] HF_CACHE overlaps HF_ARCHIVE; refusing cache access" >&2
    return 2
  fi
  if [[ "$HF_CACHE" != /* || "$HF_CACHE" == *:* || "$hub_path" != "$cache_path/"* ]]; then
    echo "[cache] HF_CACHE requires an absolute bind path without a colon and a local hub directory" >&2
    return 2
  fi
}

load_ray_hf_cache() {
  local cache_source
  if ! cache_source="$(docker container inspect --format \
      '{{if .State.Running}}{{range .Mounts}}{{if and (eq .Type "bind") (eq .Destination "/hf-cache")}}{{.Source}}{{end}}{{end}}{{end}}' \
      "$VLLM_CONTAINER")"; then
    printf '[cache] cannot inspect Ray container %s; start the head with HF_CACHE set\n' "$VLLM_CONTAINER" >&2
    return 1
  fi
  if [[ "$cache_source" != /* || ! -d "$cache_source" ]]; then
    printf '[cache] running Ray container %s requires an accessible host bind mount at /hf-cache (source: %s)\n' \
      "$VLLM_CONTAINER" "${cache_source:-missing}" >&2
    return 1
  fi
  if [[ "${HF_CACHE@a}" == *x* && ! "$HF_CACHE" -ef "$cache_source" ]]; then
    printf '[cache] HF_CACHE=%s conflicts with the Ray container %s /hf-cache bind source %s\n' \
      "$HF_CACHE" "$VLLM_CONTAINER" "$cache_source" >&2
    return 1
  fi
  export HF_CACHE="$cache_source"
  set_host_hf_cache_paths "$cache_source"
  check_hf_cache_separation
}

check_hf_cache_access() {
  local script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local python="${PYTHON:-python3}"
  check_hf_cache_separation || return 2
  mkdir -p "$HF_HUB_CACHE" || {
    echo "[cache] cannot create HF_HUB_CACHE=$HF_HUB_CACHE as UID:GID $HF_CACHE_UID:$HF_CACHE_GID" >&2
    return 1
  }
  "$python" "$script_dir/cache_access_probe.py" "$HF_HUB_CACHE"
}

check_hf_cache_access_in_image() {
  local script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  docker run --rm --pull=never --network none --user "$HF_CACHE_UID:$HF_CACHE_GID" \
    --entrypoint python3 \
    -v "$HF_CACHE:/hf-cache" \
    -v "$script_dir/cache_access_probe.py:/tmp/cache_access_probe.py:ro" \
    -e HOME=/tmp -e HF_HOME=/hf-cache -e HF_HUB_CACHE=/hf-cache/hub \
    "$VLLM_IMAGE" /tmp/cache_access_probe.py /hf-cache/hub
}

validate_execution_environment() {
  local role="$1" validate_links="${2:-1}"
  if [[ -z "$LOCAL_HOSTNAME" ]]; then
    echo "[execution] local hostname is unavailable for $role" >&2
    return 1
  fi
  if [[ "$SINGLE_NODE_ONLY" != "1" && "$validate_links" == "1" ]]; then
    validate_local_network
  fi
}

reject_solo_execution() {
  local operation="${1:-this operation}"
  if [[ "$SINGLE_NODE_ONLY" == "1" ]]; then
    echo "[execution] $operation requires a Ray cluster and cannot run with SINGLE_NODE_ONLY=1" >&2
    return 1
  fi
}

solo_resource_scope() {
  if [[ "$SINGLE_NODE_ONLY" == "1" ]]; then
    printf '%s\n' none
  else
    printf '%s\n' required
  fi
}

refuse_solo_ray_container_collision() {
  [[ "$SINGLE_NODE_ONLY" == "1" ]] || return 0
  if docker inspect -f '{{.Id}}' "$VLLM_CONTAINER" >/dev/null 2>&1; then
    if docker exec "$VLLM_CONTAINER" ray status 2>/dev/null | grep -q '^Active:'; then
      echo "[execution] refusing solo container '$VLLM_CONTAINER': it already runs a Ray runtime" >&2
      return 1
    fi
    echo "[execution] refusing solo container '$VLLM_CONTAINER': a pre-existing container is not owned by this command" >&2
    return 1
  fi
  return 0
}

validate_local_network() {
  local interface links selector
  local -a interfaces=() selectors=()
  if [[ -n "$CX_IFACE" ]]; then
    IFS=',' read -ra interfaces <<<"$CX_IFACE"
    for interface in "${interfaces[@]}"; do
      if [[ ! "$interface" =~ ^[A-Za-z0-9_.-]+$ ]] ||
          ! ip -4 -o addr show dev "$interface" | grep -q ' inet '; then
        echo "[cluster] interface '$interface' requires a local IPv4 address" >&2
        return 1
      fi
    done
  fi
  case "$NCCL_IB_DISABLE" in
    1) return 0 ;;
    0) ;;
    *) echo "[cluster] NCCL_IB_DISABLE must be 0 (RDMA) or 1 (TCP)" >&2; return 1 ;;
  esac
  if [[ -n "$NCCL_IB_HCA" ]]; then
    IFS=',' read -ra selectors <<<"$NCCL_IB_HCA"
    for selector in "${selectors[@]}"; do
      if [[ ! "$selector" =~ ^=?[A-Za-z0-9_.-]+(:[0-9]+)?$ ]]; then
        echo "[cluster] invalid NCCL_IB_HCA selector '$selector'" >&2
        return 1
      fi
    done
  fi
  if ! links="$(rdma link show)"; then
    echo "[cluster] cannot read local RDMA link state" >&2
    return 1
  fi
  awk -v selectors="$NCCL_IB_HCA" '
    BEGIN {
      count = split(selectors, requested, ",")
      exact = substr(selectors, 1, 1) == "="
    }
    $1 == "link" && / state ACTIVE / && / physical_state LINK_UP( |$)/ {
      split($2, device, "/")
      for (index_number = 1; index_number <= count; index_number++) {
        selector = requested[index_number]
        is_exact = exact || sub(/^=/, "", selector)
        sub(/^=/, "", selector)
        split(selector, parts, ":")
        if ((is_exact ? device[1] == parts[1] : index(device[1], parts[1]) == 1) &&
            (parts[2] == "" || device[2] == parts[2])) matched[index_number] = 1
      }
      active = 1
    }
    END {
      for (index_number = 1; index_number <= count; index_number++)
        if (!matched[index_number]) exit 1
      exit !active
    }
  ' <<<"$links" || {
    echo "[cluster] no active local RDMA port for NCCL_IB_HCA='${NCCL_IB_HCA}'" >&2
    return 1
  }
}

collect_ray_runtime() (
  local diagnostics_file runtime_json status=0
  local differences_log="$CONNECTX_REPO_ROOT/results/cluster_setup_differences.jsonl"
  diagnostics_file="$(mktemp)" || return 1
  trap 'rm -f "$diagnostics_file"' EXIT
  runtime_json="$(docker exec -i "$VLLM_CONTAINER" python3 - \
    "$VLLM_IMAGE" "$RAY_VERSION" "$NCCL_IB_DISABLE" "${1:-0}" \
    < "$CONNECTX_SCRIPT_DIR/cluster_runtime_fingerprint.py" 2>"$diagnostics_file")" || status=$?
  if ! python3 "$CONNECTX_SCRIPT_DIR/cluster_setup_differences.py" "$differences_log" "${OUT_DIR:-}" < "$diagnostics_file"; then
    cat "$diagnostics_file" >&2
    status=1
  fi
  (( status == 0 )) || return "$status"
  printf '%s\n' "$runtime_json"
)

load_ray_runtime() {
  local runtime_json="${1:?Ray runtime facts required}" membership
  membership="$(python3 -c '
import json
import sys
nodes = json.load(sys.stdin)
print(" ".join([nodes[0]["node_ip"], *(node["node_ip"] for node in nodes[1:])]))
' <<<"$runtime_json")" || return 1
  read -r HEAD_IP RAY_WORKER_IPS <<<"$membership"
  export HEAD_IP RAY_WORKER_IPS
}

parse_microbench_options() {
  local -a payload_sizes=()
  local repeats=""
  local sizes=""
  benchmark_node_args=()
  benchmark_driver_sizes=()
  benchmark_validator_sizes=()
  benchmark_fingerprint_options=()
  while (( $# )); do
    case "$1" in
      --sizes)
        (( ${#payload_sizes[@]} == 0 && $# > 1 )) && [[ "$2" != --* ]] || break
        shift
        while (( $# )) && [[ "$1" != --* ]]; do
          payload_sizes+=("$1")
          shift
        done
        ;;
      --repeats)
        [[ -z "$repeats" && "${2:-}" =~ ^[1-9][0-9]{0,9}$ ]] || break
        (( $2 <= 2147483647 )) || break
        repeats="$2"
        shift 2
        ;;
      --nodes|--fingerprint-only)
        (( ${#benchmark_node_args[@]} == 0 )) || break
        benchmark_node_args+=("$1")
        if [[ "$1" == --nodes ]]; then
          shift
          while (( $# )) && [[ "$1" != --* ]]; do
            benchmark_node_args+=("$1")
            shift
          done
        else
          shift
        fi
        ;;
      *) break ;;
    esac
  done
  if (( $# )); then
    echo "usage: $(basename "$0") [--nodes all | --nodes IP IP [IP ...] | --fingerprint-only] [--sizes SIZE [SIZE ...]] [--repeats COUNT]" >&2
    return 2
  fi
  if (( ${#payload_sizes[@]} )); then
    sizes="$(python3 "$HERE/../utils/message_sizes.py" "${payload_sizes[@]}")" || return 2
    benchmark_driver_sizes=("$sizes")
    read -r -a benchmark_validator_sizes <<<"$sizes"
    benchmark_validator_sizes=(--sizes "${benchmark_validator_sizes[@]}")
    benchmark_fingerprint_options+=("sizes=$sizes")
  fi
  benchmark_repeats="${repeats:-1}"
  if (( benchmark_repeats > 1 )); then benchmark_fingerprint_options+=("repeats=$benchmark_repeats"); fi
}

resolve_benchmark_nodes() {
  local default_nodes="$1" node_ip
  shift
  local available_nodes="$HEAD_IP $RAY_WORKER_IPS"
  local -a cluster_nodes selected_nodes=()
  read -r -a cluster_nodes <<<"$available_nodes"
  case "${1:-}" in
    ""|--fingerprint-only)
      if (( $# <= 1 )); then
        printf '%s\n' "$default_nodes"
        return 0
      fi
      ;;
    --nodes)
      shift
      if (( $# == 1 )) && [[ "$1" == all ]]; then
        printf '%s\n' "$available_nodes"
        return 0
      fi
      if (( $# >= 2 )); then
        local requested_nodes=""
        for node_ip in "$@"; do
          if [[ ! "$node_ip" =~ ^[0-9.]+$ || " $available_nodes " != *" $node_ip "* ]]; then
            printf '[microbench] %s is not a live Ray GPU node\n' "$node_ip" >&2
            return 2
          fi
          if [[ "$requested_nodes " == *" $node_ip "* ]]; then
            printf '[microbench] duplicate node IP %s\n' "$node_ip" >&2
            return 2
          fi
          requested_nodes+=" $node_ip"
        done
        for node_ip in "${cluster_nodes[@]}"; do
          if [[ "$requested_nodes " == *" $node_ip "* ]]; then
            selected_nodes+=("$node_ip")
          fi
        done
        printf '%s\n' "${selected_nodes[*]}"
        return 0
      fi
      ;;
  esac
  echo "usage: $(basename "$0") [--fingerprint-only | --nodes all | --nodes IP IP [IP ...]]" >&2
  return 2
}

# One physical head GPU and its local cache are shared by every campaign,
# regardless of output directory or serving-container name. Every repository
# command that changes or measures these resources takes this same lock.
_resource_lock_id="$(hostname -s 2>/dev/null || printf 'unknown-host')"
export CAMPAIGN_LOCK_FILE="${CAMPAIGN_LOCK_FILE:-${RESOURCE_LOCK_FILE:-/tmp/dgx-spark-resources_${_resource_lock_id}.lock}}"
export RESOURCE_LOCK_FILE="$CAMPAIGN_LOCK_FILE"
export RESOURCE_LOCK_WAIT_SECONDS="${RESOURCE_LOCK_WAIT_SECONDS:-3600}"
export RESOURCE_WAIT_TIMEOUT_SECONDS="${RESOURCE_WAIT_TIMEOUT_SECONDS:-1800}"
export RESOURCE_WAIT_INTERVAL_SECONDS="${RESOURCE_WAIT_INTERVAL_SECONDS:-5}"
unset _resource_lock_id

acquire_resource_lock() {
  if [[ "${CAMPAIGN_LOCK_HELD:-0}" == "1" && -n "${CAMPAIGN_LOCK_FD:-}" \
        && -e "/proc/$$/fd/$CAMPAIGN_LOCK_FD" ]]; then
    local inherited_path expected_path
    inherited_path="$(readlink "/proc/$$/fd/$CAMPAIGN_LOCK_FD" 2>/dev/null || true)"
    expected_path="$(readlink -f "$CAMPAIGN_LOCK_FILE" 2>/dev/null || true)"
    if [[ "$inherited_path" == "$expected_path" ]] \
        && flock -n "$CAMPAIGN_LOCK_FD"; then
      export RESOURCE_LOCK_INHERITED=1
      return 0
    fi
  fi
  unset CAMPAIGN_LOCK_HELD CAMPAIGN_LOCK_FD

  if [[ ! "$RESOURCE_LOCK_WAIT_SECONDS" =~ ^[0-9]+$ ]]; then
    echo "[resources] RESOURCE_LOCK_WAIT_SECONDS must be a non-negative integer" >&2
    return 2
  fi
  # flock(2) locks an inode through any descriptor and never needs write
  # permission, so open an EXISTING lock file read-only. That matters on a
  # shared head node: /tmp is sticky and world-writable, and under
  # fs.protected_regular=2 the kernel refuses the O_CREAT open that `>` always
  # performs whenever the file belongs to another user -- whatever its mode is,
  # so chmod cannot fix it. Only creating the file for the first time needs
  # write access, and that is a plain create in a directory we can write.
  # The open is also checked rather than redirected: `exec` without a command
  # applies its redirections to the shell permanently, so a `2>/dev/null` here
  # would survive the success path and silently discard every later error.
  if [[ -e "$CAMPAIGN_LOCK_FILE" ]]; then
    if ! exec {CAMPAIGN_LOCK_FD}<"$CAMPAIGN_LOCK_FILE"; then
      echo "[resources] resource lock exists but is not readable:" >&2
      ls -l "$CAMPAIGN_LOCK_FILE" >&2 2>/dev/null || true
      echo "[resources] make it readable (chmod a+r) so every user on this host" \
           "can take the same lock." >&2
      return 1
    fi
  else
    # Create a read-only lock inode so another account can open it to take the
    # same flock. Noclobber makes simultaneous first use safe.
    if ! (umask 0222; set -o noclobber; : >"$CAMPAIGN_LOCK_FILE") 2>/dev/null \
        && [[ ! -e "$CAMPAIGN_LOCK_FILE" ]]; then
      echo "[resources] cannot create the resource lock $CAMPAIGN_LOCK_FILE" >&2
      echo "[resources] its directory must be writable by this user" >&2
      return 1
    fi
    if ! exec {CAMPAIGN_LOCK_FD}<"$CAMPAIGN_LOCK_FILE"; then
      echo "[resources] cannot open the resource lock $CAMPAIGN_LOCK_FILE" >&2
      return 1
    fi
  fi
  if ! flock -n "$CAMPAIGN_LOCK_FD"; then
    echo "[resources] another repository operation holds $CAMPAIGN_LOCK_FILE; waiting up to ${RESOURCE_LOCK_WAIT_SECONDS}s" >&2
    if ! flock -w "$RESOURCE_LOCK_WAIT_SECONDS" "$CAMPAIGN_LOCK_FD"; then
      echo "[resources] timed out waiting for $CAMPAIGN_LOCK_FILE" >&2
      return 1
    fi
  fi
  export CAMPAIGN_LOCK_FD
  export CAMPAIGN_LOCK_HELD=1
  export RESOURCE_LOCK_INHERITED=0
}

# Existing callers use this name; it now takes the shared resource lock.
acquire_campaign_lock() { acquire_resource_lock; }

resource_check_once() {
  local worker_scope="${1:-auto}" mode="${2:-all}"
  local local_output="" worker_output="" local_status=0 worker_status=0
  local container_running=0 check_worker=0 ray_status=""
  local manager="$CONNECTX_SCRIPT_DIR/resource_manager.py"
  local python="${RESOURCE_MANAGER_PYTHON:-python3}"

  case "$worker_scope" in auto|required|none) ;; *)
    echo "[resources] invalid worker scope '$worker_scope'" >&2; return 2 ;; esac
  if [[ "$SINGLE_NODE_ONLY" == "1" ]]; then
    case "$worker_scope" in
      required)
        echo "[resources] worker scope required is invalid with SINGLE_NODE_ONLY=1" >&2
        return 2
        ;;
      auto) worker_scope=none ;;
    esac
  fi
  case "$mode" in all|serving) ;; *)
    echo "[resources] invalid resource-check mode '$mode'" >&2; return 2 ;; esac

  if local_output="$("$python" "$manager" --mode "$mode" 2>&1)"; then
    local_status=0
  else
    local_status=$?
  fi
  if (( local_status > 1 )); then
    printf '%s\n' "$local_output" >&2
    return 2
  fi

  if [[ "$worker_scope" != "none" ]]; then
    if docker inspect -f '{{.State.Running}}' "$VLLM_CONTAINER" 2>/dev/null \
        | grep -q '^true$'; then
      container_running=1
    fi
  fi
  if [[ "$worker_scope" == "required" ]]; then
    check_worker=1
  elif [[ "$worker_scope" == "auto" && "$container_running" == "1" ]]; then
    ray_status="$(docker exec "$VLLM_CONTAINER" ray status 2>/dev/null || true)"
    [[ "$ray_status" == *"Active:"* ]] && check_worker=1
  fi
  if [[ "$check_worker" == "1" ]]; then
    if [[ "$container_running" != "1" ]]; then
      echo "[resources] UNKNOWN: required Ray container $VLLM_CONTAINER is not running" >&2
      return 2
    fi
    local -a worker_check_args=(--mode "$mode" --ray)
    if [[ "$worker_scope" == "required" ]]; then
      worker_check_args+=(--expected-nodes "${RAY_CLUSTER_NODE_COUNT:-0}")
    fi
    if worker_output="$(docker exec -i "$VLLM_CONTAINER" python3 - "${worker_check_args[@]}" \
        < "$manager" 2>&1)"; then
      worker_status=0
    else
      worker_status=$?
    fi
    if (( worker_status > 1 )) || \
        { (( worker_status == 1 )) && [[ "$worker_output" != *"[resources] BUSY"* ]]; }; then
      printf '%s\n' "$worker_output" >&2
      return 2
    fi
  fi

  [[ -n "$local_output" ]] && printf '%s\n' "$local_output"
  [[ -n "$worker_output" ]] && printf '%s\n' "$worker_output"
  if (( local_status == 1 || worker_status == 1 )); then
    return 1
  fi
}

wait_for_resources_idle() {
  local worker_scope="${1:-auto}" mode="${2:-all}"
  local elapsed=0 status=0 output=""
  if [[ ! "$RESOURCE_WAIT_TIMEOUT_SECONDS" =~ ^[0-9]+$ \
        || ! "$RESOURCE_WAIT_INTERVAL_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
    echo "[resources] wait timeout must be non-negative and interval must be positive" >&2
    return 2
  fi
  while :; do
    if output="$(resource_check_once "$worker_scope" "$mode" 2>&1)"; then
      echo "$output"
      return 0
    else
      status=$?
    fi
    if (( status != 1 )); then
      [[ -n "$output" ]] && printf '%s\n' "$output" >&2
      echo "[resources] availability could not be confirmed; refusing to proceed" >&2
      return 2
    fi
    if (( elapsed >= RESOURCE_WAIT_TIMEOUT_SECONDS )); then
      printf '%s\n' "$output" >&2
      echo "[resources] timed out after ${elapsed}s waiting for idle resources" >&2
      return 1
    fi
    echo "[resources] resources are occupied; waiting (${elapsed}/${RESOURCE_WAIT_TIMEOUT_SECONDS}s)" >&2
    [[ -n "$output" ]] && printf '%s\n' "$output" >&2
    sleep "$RESOURCE_WAIT_INTERVAL_SECONDS"
    elapsed=$((elapsed + RESOURCE_WAIT_INTERVAL_SECONDS))
  done
}

