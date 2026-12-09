#!/usr/bin/env bash
# Start a Ray head or join one worker inside the vLLM container.
# HF_CACHE selects the node-local host directory mounted at /hf-cache.
#   scripts/start_ray.sh head
#   scripts/start_ray.sh worker <head-address>:6379
#   scripts/start_ray.sh stop
# Ray runs inside the vLLM container at the version pinned by RAY_VERSION and
# scripts/ray-runtime-constraints.txt. The constraints file pins its dependencies
# on every node.
#
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/connectx_env.sh"
reject_solo_execution "Ray cluster management" || exit 2

ROLE="${1:-head}"
TORCHINDUCTOR_AUTOGRAD_CACHE="${TORCHINDUCTOR_AUTOGRAD_CACHE:-0}"
case "$ROLE" in
  head|stop)
    (( $# <= 1 )) || exit 2
    ;;
  worker)
    RAY_ADDRESS="${2:-${RAY_ADDRESS:-}}"
    if (( $# > 2 )) || [[ ! "$RAY_ADDRESS" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*:([0-9]{1,5})$ ]] ||
        (( 10#${BASH_REMATCH[1]} < 1 || 10#${BASH_REMATCH[1]} > 65535 )); then
      echo "[ray] worker requires a head address in host:port form" >&2
      exit 2
    fi
    ;;
  *) echo "usage: start_ray.sh [head|worker <head-address>:6379|stop]" >&2; exit 2 ;;
esac
RAY_PORT="${RAY_PORT:-6379}"
if [[ "$ROLE" != stop ]]; then
  if [[ ! "$RAY_PORT" =~ ^[0-9]{1,5}$ ]] || (( 10#$RAY_PORT < 1 || 10#$RAY_PORT > 65535 )); then
    echo "[ray] RAY_PORT must be in [1, 65535]" >&2
    exit 2
  fi
  if [[ -n "${RAY_NODE_IP:-}" ]] &&
      ! ip -4 -o addr show | awk '{ split($4, address, "/"); print address[1] }' | grep -Fx "$RAY_NODE_IP" >/dev/null; then
    echo "[ray] RAY_NODE_IP must be an IPv4 address assigned to this host" >&2
    exit 2
  fi
fi
acquire_resource_lock || exit 1
if [[ "$ROLE" == "stop" ]]; then
  wait_for_resources_idle auto serving || exit 1
else
  wait_for_resources_idle auto || exit 1
fi

# The local serving image contains the pinned Ray runtime.
RAY_CONSTRAINTS="$HERE/ray-runtime-constraints.txt"
LOCKED_RAY_VERSION="$(awk -F '==' '$1 == "ray" { print $2; exit }' "$RAY_CONSTRAINTS")"
if [[ -z "$LOCKED_RAY_VERSION" || "$RAY_VERSION" != "$LOCKED_RAY_VERSION" ]]; then
  echo "[ray] RAY_VERSION=$RAY_VERSION does not match $RAY_CONSTRAINTS (ray==$LOCKED_RAY_VERSION)" >&2
  echo "[ray] update RAY_VERSION and the constraints file together" >&2
  exit 2
fi

docker_common=( --pull=never --name "$VLLM_CONTAINER" --label org.dgx-spark.benchmark.ray=1 --gpus all --network host --ipc=host --cap-add=IPC_LOCK --ulimit memlock=-1:-1
  -e NCCL_IB_DISABLE="$NCCL_IB_DISABLE" -e NCCL_DEBUG="$NCCL_DEBUG"
  -e BENCH_RAY_ROLE="$ROLE" -e BENCH_HOSTNAME="$LOCAL_HOSTNAME"
  -e NCCL_DEBUG_SUBSYS="$NCCL_DEBUG_SUBSYS"
  -e NCCL_IB_HCA="$NCCL_IB_HCA" -e NCCL_NET_PLUGIN="$NCCL_NET_PLUGIN"
  -e NCCL_IB_GID_INDEX="$NCCL_IB_GID_INDEX"
  -e NCCL_NSOCKS_PERTHREAD="${NCCL_NSOCKS_PERTHREAD:-1}"
  -e NCCL_SOCKET_NTHREADS="${NCCL_SOCKET_NTHREADS:-1}"
  -e TORCHINDUCTOR_AUTOGRAD_CACHE="$TORCHINDUCTOR_AUTOGRAD_CACHE"
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e HF_HUB_DISABLE_TELEMETRY=1
  -e RAY_USAGE_STATS_ENABLED=0 -e VLLM_NO_USAGE_STATS=1
  -e HF_HOME=/hf-cache -e HF_HUB_CACHE=/hf-cache/hub
  -e HF_MODULES_CACHE=/hf-cache/modules
  -e HF_CACHE_UID="$HF_CACHE_UID" -e HF_CACHE_GID="$HF_CACHE_GID"
  -e HF_HUB_DISABLE_SHARED_BLOBS="$HF_HUB_DISABLE_SHARED_BLOBS"
  -e BENCH_VLLM_IMAGE="$VLLM_IMAGE" -e BENCH_RAY_VERSION="$RAY_VERSION"
  --entrypoint /bin/bash
  -v "$HF_CACHE":/hf-cache )
if [[ -n "$NCCL_SOCKET_IFNAME" ]]; then docker_common+=( -e NCCL_SOCKET_IFNAME ); fi
if [[ -n "$GLOO_SOCKET_IFNAME" ]]; then docker_common+=( -e GLOO_SOCKET_IFNAME ); fi
if [[ -d /dev/infiniband ]]; then
  docker_common+=( --device=/dev/infiniband )
fi
if [[ -n "$CONTAINER_DNS" ]]; then docker_common+=( --dns "$CONTAINER_DNS" ); fi
# Ray workers serve exclusively from the preflighted, mounted cache.  Do not
# pass registry credentials into these long-lived offline containers.

show_container_logs() {
  echo "[ray] $VLLM_CONTAINER is not running; recent container logs:"
  docker logs --tail 200 "$VLLM_CONTAINER" || true
  echo "[ray] container state:"
  docker ps -a --filter "name=$VLLM_CONTAINER" || true
}

require_running() {
  local waited=0 timeout=180 status=""
  while (( waited < timeout )); do
    if ! docker inspect -f '{{.State.Running}}' "$VLLM_CONTAINER" 2>/dev/null | grep -q true; then
      show_container_logs
      exit 1
    fi
    status="$(docker exec "$VLLM_CONTAINER" ray status 2>/dev/null || true)"
    if grep -q '^Active:' <<<"$status"; then
      break
    fi
    sleep 3
    waited=$((waited + 3))
  done
  if (( waited >= timeout )); then
    echo "[ray] timed out after ${timeout}s waiting for ray status" >&2
    show_container_logs
    exit 1
  fi
  echo "[ray] status:"
  printf '%s\n' "$status"
}

remove_ray_container() {
  local container_ids
  if [[ ! "$VLLM_CONTAINER" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    echo "[ray] invalid container name: $VLLM_CONTAINER" >&2
    return 1
  fi
  container_ids="$(docker ps -a --no-trunc --filter "name=^/${VLLM_CONTAINER//./\\.}$" --format '{{.ID}}')" || return 1
  if [[ -v DGX_CLUSTER_EXPECTED_CONTAINER_ID && "$container_ids" != "$DGX_CLUSTER_EXPECTED_CONTAINER_ID" ]]; then
    echo "[ray] container identity changed before removal: $VLLM_CONTAINER" >&2
    return 1
  fi
  if [[ -z "$container_ids" ]]; then
    echo "[ray] container absent"
    return 0
  fi
  if [[ ! "$container_ids" =~ ^[0-9a-f]{64}$ ]]; then
    echo "[ray] cannot establish a unique container identity: $VLLM_CONTAINER" >&2
    return 1
  fi
  docker rm -f "$container_ids" >/dev/null || return 1
  container_ids="$(docker ps -a --no-trunc --filter "name=^/${VLLM_CONTAINER//./\\.}$" --format '{{.ID}}')" || return 1
  if [[ -n "$container_ids" ]]; then
    echo "[ray] container still present: $VLLM_CONTAINER" >&2
    return 1
  fi
  echo "[ray] container removed"
}

if [[ "$ROLE" == "stop" ]]; then
  remove_ray_container
  exit 0
fi

validate_local_network || exit 1
if [[ "$NCCL_IB_DISABLE" == "0" && ! -d /dev/infiniband ]]; then
  echo "[ray] RDMA requires the host /dev/infiniband device directory" >&2
  exit 1
fi
check_hf_cache_access
check_hf_cache_access_in_image
if ! docker run --rm --pull=never --network none --entrypoint python3 "$VLLM_IMAGE" \
    -c 'import ray, sys; sys.exit(0 if ray.__version__ == sys.argv[1] else 1)' "$RAY_VERSION"; then
  echo "[ray] local image $VLLM_IMAGE must include ray==$RAY_VERSION" >&2
  exit 1
fi

ray_arguments=(--head "--port=$RAY_PORT")
if [[ "$ROLE" == "worker" ]]; then
  ray_arguments=("--address=$RAY_ADDRESS")
fi
if [[ -z "${RAY_NODE_IP:-}" && ( "$ROLE" == "worker" || -n "$CX_IFACE" ) ]]; then
  if [[ "$ROLE" == "worker" ]]; then
    head_ipv4="$(getent ahostsv4 "${RAY_ADDRESS%:*}" | awk 'NR==1 {print $1}')" || exit 1
    if [[ -z "$head_ipv4" ]]; then
      echo "[ray] could not resolve ${RAY_ADDRESS%:*} to an IPv4 address" >&2
      exit 1
    fi
    RAY_NODE_IP="$(ip -4 route get "$head_ipv4" | awk '{for (field=1; field<NF; field++) if ($field=="src") {print $(field+1); exit}}')" || {
      echo "[ray] no IPv4 route to $head_ipv4; check the route or set RAY_NODE_IP" >&2
      exit 1
    }
  else
    RAY_NODE_IP="$(ip -4 -o addr show dev "${CX_IFACE%%,*}" | awk 'NR==1 {split($4, address, "/"); print address[1]}')"
  fi
  if [[ -z "$RAY_NODE_IP" ]]; then
    echo "[ray] could not determine the local address; set RAY_NODE_IP" >&2
    exit 1
  fi
fi
if [[ "$VLLM_IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]] &&
    image_runtime_digest="$(docker image inspect --format '{{json .}}' "$VLLM_IMAGE" \
      | python3 "$HERE/ray_image_fingerprint.py" "$VLLM_IMAGE")"; then
  docker_common+=( -e BENCH_VLLM_IMAGE_RUNTIME_DIGEST="$image_runtime_digest" )
fi
if host_platform_json="$(python3 - "$HERE" <<'PY_HOST_PLATFORM'
import json
import sys

sys.path.insert(0, sys.argv[1])
from system_snapshot import host_platform_facts

print(json.dumps(host_platform_facts(), sort_keys=True, separators=(",", ":")))
PY_HOST_PLATFORM
)"; then
  docker_common+=( -e BENCH_HOST_PLATFORM="$host_platform_json" )
else
  echo "[ray] WARNING: host platform inventory unavailable; continuing" >&2
fi
if [[ -v DGX_CLUSTER_EXPECTED_CONTAINER_ID ]]; then
  remove_ray_container || exit 1
else
  docker rm -f "$VLLM_CONTAINER" >/dev/null 2>&1 || true
fi
docker run -d "${docker_common[@]}" -e VLLM_HOST_IP="${RAY_NODE_IP:-}" "$VLLM_IMAGE" \
  -lc 'umask 0002
    if [[ -z "$VLLM_HOST_IP" ]]; then
      export VLLM_HOST_IP="$(python3 -c "import ray; print(ray.util.get_node_ip_address())")"
    fi
    printf "[ray] local address %s
" "$VLLM_HOST_IP"
    exec ray start --node-ip-address="$VLLM_HOST_IP" --block "$@"
  ' -- "${ray_arguments[@]}"
require_running
