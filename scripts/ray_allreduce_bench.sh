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
parse_microbench_options "$@" || exit $?
source "$HERE/../utils/campaign_output.sh"
campaign_resolve_out_dir
campaign_reject_existing_implicit_out_dir || exit 1
acquire_campaign_lock || exit 1

PORT="${ALLREDUCE_PORT:-29517}"
# Floor calibrated on this cluster 2026-10-12: NCCL RDMA all-reduce plateaus
# at 19.4-23.6 GB/s at 1 GiB. 16 GB/s (~13% below the lowest healthy run)
# accepts a healthy RDMA link and rejects the TCP-socket fallback
# (2.09 GB/s) and any misrouted path. A TCP fallback campaign must lower
# ALLREDUCE_MIN_1G_BUSBW_GBPS explicitly.
MIN_1G_BUSBW="${ALLREDUCE_MIN_1G_BUSBW_GBPS:-16}"
if ! python3 - "$PORT" "$MIN_1G_BUSBW" <<'PY_VALIDATE'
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
selected_nodes="$(resolve_benchmark_nodes "$all_nodes" "${benchmark_node_args[@]}")" || exit $?
observed_runtime_sha256="$(printf '%s' "$cluster_runtime_json" | sha256sum | awk '{print $1}')"
if [[ -n "${CAMPAIGN_RAY_RUNTIME_SHA256:-}" && "$observed_runtime_sha256" != "$CAMPAIGN_RAY_RUNTIME_SHA256" ]]; then
  echo "[microbench] Ray membership or runtime changed during the campaign" >&2
  exit 1
fi
CLUSTER_RUNTIME_FINGERPRINT="$observed_runtime_sha256"
SOURCE_FINGERPRINT="$(sha256sum "$HERE/ray_allreduce_bench.py" \
  "$HERE/ray_allreduce_bench.sh" | sha256sum | awk '{print $1}')"
fingerprint_inputs=("$CLUSTER_RUNTIME_FINGERPRINT" "$SOURCE_FINGERPRINT" "$PORT"
  "$NCCL_IB_DISABLE" "$MIN_1G_BUSBW")
driver_flags=(--require-full-cluster)
result_prefix=allreduce_ray
if [[ "$selected_nodes" != "$all_nodes" ]]; then
  fingerprint_inputs+=("$selected_nodes")
  driver_flags=()
  result_prefix=allreduce_subset
fi
ARTIFACT_FINGERPRINT="$(printf '%s\n' "${fingerprint_inputs[@]}" \
  "${benchmark_fingerprint_options[@]}" | sha256sum | awk '{print $1}')"
if [[ "${benchmark_node_args[0]:-}" == "--fingerprint-only" ]]; then
  printf '%s\n' "$ARTIFACT_FINGERPRINT"
  exit 0
fi

wait_for_resources_idle required || exit 1

mkdir -p "$CAMPAIGN_RESULTS_DIR" "$CAMPAIGN_LOGS_DIR"
validator_python="${PYTHON:-$HERE/../.venv/bin/python}"
if [[ -z "${PYTHON:-}" && ! -x "$validator_python" ]]; then validator_python=python3; fi
batch_stem="${result_prefix}_${ARTIFACT_FINGERPRINT}_$(date +%Y%m%d-%H%M%S-%N)"

run_allreduce() (
  local stem="$1" output temporary raw_log diagnostic_log
  output="$CAMPAIGN_RESULTS_DIR/$stem.csv"
  temporary="$output.tmp.$$"
  raw_log="$CAMPAIGN_LOGS_DIR/${stem}_raw.log"
  diagnostic_log="$CAMPAIGN_LOGS_DIR/${stem}_nccl.log"
  trap 'rm -f "$temporary"' EXIT
  docker exec -i \
    -e NCCL_IB_DISABLE="$NCCL_IB_DISABLE" -e NCCL_DEBUG="$NCCL_DEBUG" \
    "$VLLM_CONTAINER" python3 -u - "${driver_flags[@]}" "$selected_nodes" "$PORT" \
    "$MIN_1G_BUSBW" "${benchmark_driver_sizes[@]}" \
    < "$HERE/ray_allreduce_bench.py" 2> >(tee "$diagnostic_log" >&2) | tee "$raw_log"

  # Ray status and benchmark CSV rows share stdout.
  grep -E '^(bytes,|[0-9]+,)' "$raw_log" > "$temporary"
  "$validator_python" "$HERE/validate_microbench.py" allreduce "$temporary" \
    "${benchmark_validator_sizes[@]}"
  mv "$temporary" "$output"
  trap - EXIT
  echo "[microbench] wrote $output"
)

for (( repeat = 1; repeat <= benchmark_repeats; repeat++ )); do
  stem="$batch_stem"
  if (( benchmark_repeats > 1 )); then stem+="-r${repeat}of${benchmark_repeats}"; fi
  run_allreduce "$stem"
done
