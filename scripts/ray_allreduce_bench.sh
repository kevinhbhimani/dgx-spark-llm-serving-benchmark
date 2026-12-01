#!/usr/bin/env bash
# Cluster-wide all-reduce microbenchmark through the Ray cluster (no SSH or MPI
# needed); scripts/run_job.sh uses it as the RDMA gate. Run on the head node
# with Ray up on each node and NO model
# being served.
# Use --nodes IP IP [IP ...] to measure a subset of the live Ray GPU nodes.
#
# Writes result CSVs under $OUT_DIR/results/ and diagnostic streams under
# $OUT_DIR/logs/.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/connectx_env.sh"
reject_solo_execution "all-reduce benchmarking" || exit 2
source "$HERE/../utils/campaign_output.sh"
campaign_resolve_out_dir
campaign_reject_existing_implicit_out_dir || exit 1
acquire_campaign_lock || exit 1

PORT="${ALLREDUCE_PORT:-29517}"
# Floor calibrated on this cluster 2026-10-12: NCCL RDMA all-reduce plateaus
# at 19.4-23.6 GB/s at 1 GiB. 16 GB/s (~13% below the lowest healthy run)
# accepts a healthy RDMA link and rejects the TCP-socket fallback
# (2.09 GB/s) and any misrouted path. A TCP fallback campaign must lower
# ALLREDUCE_MIN_1G_BUSBW_GBPS explicitly. RDMA 8-byte latency measured
# 22-63 us; the 100 us ceiling rejects the socket path, which sits in the
# millisecond range. Keep in sync with ray_allreduce_bench.py/validate_campaign.py.
MIN_1G_BUSBW="${ALLREDUCE_MIN_1G_BUSBW_GBPS:-16}"
MAX_8B_LATENCY="${ALLREDUCE_MAX_8B_LATENCY_S:-0.0001}"
if ! python3 - "$PORT" "$MIN_1G_BUSBW" "$MAX_8B_LATENCY" <<'PY_VALIDATE'
import math
import sys

try:
    port = int(sys.argv[1])
    values = [float(value) for value in sys.argv[2:]]
except ValueError:
    raise SystemExit(1)
raise SystemExit(0 if 1 <= port <= 65535
                 and all(math.isfinite(value) and value > 0 for value in values)
                 else 1)
PY_VALIDATE
then
  echo "[microbench] invalid port or acceptance threshold" >&2
  exit 2
fi

cluster_runtime_json="$(collect_ray_runtime "${RAY_CLUSTER_NODE_COUNT:-0}")"
load_ray_runtime "$cluster_runtime_json" || exit 1
if [[ -z "$RAY_WORKER_IPS" ]]; then
  echo "[microbench] at least two Ray GPU nodes are required" >&2
  exit 1
fi
all_nodes="$HEAD_IP $RAY_WORKER_IPS"
selected_nodes="$(resolve_benchmark_nodes "$all_nodes" "$@")" || exit $?
observed_runtime_sha256="$(printf '%s' "$cluster_runtime_json" | sha256sum | awk '{print $1}')"
if [[ -n "${CAMPAIGN_RAY_RUNTIME_SHA256:-}" && "$observed_runtime_sha256" != "$CAMPAIGN_RAY_RUNTIME_SHA256" ]]; then
  echo "[microbench] Ray membership or runtime changed during the campaign" >&2
  exit 1
fi
CLUSTER_RUNTIME_FINGERPRINT="$observed_runtime_sha256"
SOURCE_FINGERPRINT="$(sha256sum "$HERE/ray_allreduce_bench.py" \
  "$HERE/ray_allreduce_bench.sh" | sha256sum | awk '{print $1}')"
fingerprint_inputs=("$CLUSTER_RUNTIME_FINGERPRINT" "$SOURCE_FINGERPRINT" "$PORT"
  "$NCCL_IB_DISABLE" "$MIN_1G_BUSBW" "$MAX_8B_LATENCY")
driver_flags=(--require-full-cluster)
result_prefix=allreduce_ray
if [[ "$selected_nodes" != "$all_nodes" ]]; then
  fingerprint_inputs+=("$selected_nodes")
  driver_flags=()
  result_prefix=allreduce_subset
fi
ARTIFACT_FINGERPRINT="$(printf '%s\n' "${fingerprint_inputs[@]}" | sha256sum | awk '{print $1}')"
if [[ "${1:-}" == "--fingerprint-only" ]]; then
  printf '%s\n' "$ARTIFACT_FINGERPRINT"
  exit 0
fi

wait_for_resources_idle required || exit 1

mkdir -p "$CAMPAIGN_RESULTS_DIR" "$CAMPAIGN_LOGS_DIR"
RESULT="$CAMPAIGN_RESULTS_DIR/${result_prefix}_${ARTIFACT_FINGERPRINT}_$(date +%Y%m%d-%H%M%S-%N).csv"
TMP="$RESULT.tmp.$$"
RAW="$CAMPAIGN_LOGS_DIR/$(basename "${RESULT%.csv}")_raw.log"
DIAG="$CAMPAIGN_LOGS_DIR/$(basename "${RESULT%.csv}")_nccl.log"
trap 'rm -f "$TMP"' EXIT
docker exec -i \
  -e NCCL_IB_DISABLE="$NCCL_IB_DISABLE" -e NCCL_DEBUG="$NCCL_DEBUG" \
  "$VLLM_CONTAINER" python3 -u - "${driver_flags[@]}" "$selected_nodes" "$PORT" \
  "$MIN_1G_BUSBW" "$MAX_8B_LATENCY" \
  < "$HERE/ray_allreduce_bench.py" 2> >(tee "$DIAG" >&2) | tee "$RAW"

# Ray may print cluster messages on stdout; retain the raw stream but keep the
# published CSV limited to data. The Python driver verifies every rank sweep.
grep -E '^(bytes,|[0-9]+,)' "$RAW" > "$TMP"
validator_python="${PYTHON:-$HERE/../.venv/bin/python}"
if [[ -z "${PYTHON:-}" && ! -x "$validator_python" ]]; then validator_python=python3; fi
"$validator_python" "$HERE/validate_microbench.py" allreduce "$TMP"

# Only a successful complete pipeline becomes a resumable campaign artifact.
# A failed docker/Ray/NCCL run leaves no allreduce_ray_*.csv for run_job.sh to
# mistake as completed on its next invocation.
mv "$TMP" "$RESULT"
trap - EXIT

echo "[microbench] wrote $RESULT"
echo "[microbench] accepted: 1GiB busbw >= $MIN_1G_BUSBW GB/s and 8B min_s <= $MAX_8B_LATENCY s"
echo "[microbench] 1GiB busbw is normalized all-reduce bandwidth; 8B min_s is the collective latency floor"
