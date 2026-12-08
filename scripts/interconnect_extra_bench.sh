#!/usr/bin/env bash
# Supplementary interconnect microbench: two-node all-reduce and send/recv
# (point-to-point) through the Ray cluster, no SSH needed. Companion to
# ray_allreduce_bench.sh; adds the PP-primitive (p2p) measurement and records
# the transport NCCL used, so the paper can contrast TP's all-reduce cost with
# PP's activation hand-off on the same link, and compare TCP sockets vs RoCE.
#
# Run on the head node with Ray up on each node and no model being served.
# Use --nodes all or --nodes IP IP [IP ...] to measure every selected pair.
# The transport is whatever Ray was started with. RDMA is the default
# (NCCL_IB_DISABLE=0 in connectx_env.sh). To measure the TCP-socket fallback,
# restart Ray on both nodes with NCCL_IB_DISABLE=1 and rerun; each CSV
# carries its own transport column, so runs never overwrite each other:
#
#   scripts/start_ray.sh head            # run worker command on the other host
#   scripts/interconnect_extra_bench.sh                      # -> transport=roce
#   # then, the TCP fallback:
#   NCCL_IB_DISABLE=1 scripts/start_ray.sh head   # and on the worker
#   scripts/interconnect_extra_bench.sh                      # -> transport=tcp
#
# Writes result CSVs under $OUT_DIR/results/ and diagnostic streams under
# $OUT_DIR/logs/.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/connectx_env.sh"
reject_solo_execution "interconnect microbenchmarking" || exit 2
parse_microbench_options "$@" || exit $?
source "$HERE/../utils/campaign_output.sh"
campaign_resolve_out_dir
campaign_reject_existing_implicit_out_dir || exit 1
acquire_campaign_lock || exit 1

PORT="${INTERCONNECT_PORT:-29518}"
if ! [[ "$PORT" =~ ^[0-9]{1,5}$ ]] || (( 10#$PORT < 1 || 10#$PORT > 65535 )); then
  echo "[microbench] INTERCONNECT_PORT must be in [1, 65535]" >&2
  exit 2
fi
cluster_runtime_json="$(collect_ray_runtime "${RAY_CLUSTER_NODE_COUNT:-0}")"
load_ray_runtime "$cluster_runtime_json" || exit 1
if [[ -z "$RAY_WORKER_IPS" ]]; then
  echo "[microbench] at least two Ray GPU nodes are required" >&2
  exit 1
fi
read -r first_worker_ip _ <<<"$RAY_WORKER_IPS"
selected_nodes="$(resolve_benchmark_nodes "$HEAD_IP $first_worker_ip" "${benchmark_node_args[@]}")" || exit $?
observed_runtime_sha256="$(printf '%s' "$cluster_runtime_json" | sha256sum | awk '{print $1}')"
if [[ -n "${CAMPAIGN_RAY_RUNTIME_SHA256:-}" && "$observed_runtime_sha256" != "$CAMPAIGN_RAY_RUNTIME_SHA256" ]]; then
  echo "[microbench] Ray membership or runtime changed during the campaign" >&2
  exit 1
fi
CLUSTER_RUNTIME_FINGERPRINT="$observed_runtime_sha256"
SOURCE_FINGERPRINT="$(sha256sum "$HERE/ray_interconnect_bench.py" \
  "$HERE/interconnect_extra_bench.sh" | sha256sum | awk '{print $1}')"
ARTIFACT_FINGERPRINT="$(printf '%s\n' "$CLUSTER_RUNTIME_FINGERPRINT" "$SOURCE_FINGERPRINT" \
  "$PORT" "$NCCL_IB_DISABLE" "${benchmark_fingerprint_options[@]}" | sha256sum | awk '{print $1}')"
if [[ "${benchmark_node_args[0]:-}" == "--fingerprint-only" ]]; then
  printf '%s\n' "$ARTIFACT_FINGERPRINT"
  exit 0
fi

wait_for_resources_idle required || exit 1

expected_transport=roce
if [[ "$NCCL_IB_DISABLE" == "1" ]]; then expected_transport=tcp; fi
validator_python="${PYTHON:-$HERE/../.venv/bin/python}"
if [[ -z "${PYTHON:-}" && ! -x "$validator_python" ]]; then validator_python=python3; fi

run_pair_once() (
  local first_ip="$1" second_ip="$2" results_dir="$3" logs_dir="$4" stem="$5"
  local output temporary raw_log diagnostic_log
  output="$results_dir/$stem.csv"
  temporary="$output.tmp.$$"
  raw_log="$logs_dir/${stem}_raw.log"
  diagnostic_log="$logs_dir/${stem}_nccl.log"
  trap 'rm -f "$temporary"' EXIT

  echo "[microbench] measuring $first_ip and $second_ip"
  docker exec -i \
    -e NCCL_IB_DISABLE="$NCCL_IB_DISABLE" -e NCCL_DEBUG="$NCCL_DEBUG" \
    "$VLLM_CONTAINER" python3 -u - "$first_ip" "$second_ip" "$PORT" "${benchmark_driver_sizes[@]}" \
    < "$HERE/ray_interconnect_bench.py" 2> >(tee "$diagnostic_log" >&2) | tee "$raw_log"

  # Ray status and benchmark CSV rows share stdout.
  grep -E '^(collective|allreduce|sendrecv),' "$raw_log" > "$temporary"
  "$validator_python" "$HERE/validate_microbench.py" interconnect "$temporary" \
    --expected-transport "$expected_transport" "${benchmark_validator_sizes[@]}"
  mv "$temporary" "$output"
  trap - EXIT
  echo "[microbench] wrote $output"
)

run_pair() {
  local first_ip="$1" second_ip="$2" results_dir="$3" logs_dir="$4" pair_fingerprint="$5"
  local batch_stem stem repeat
  mkdir -p "$results_dir" "$logs_dir"
  batch_stem="interconnect_extra_${pair_fingerprint}_$(date +%Y%m%d-%H%M%S-%N)"
  for (( repeat = 1; repeat <= benchmark_repeats; repeat++ )); do
    stem="$batch_stem"
    if (( benchmark_repeats > 1 )); then stem+="-r${repeat}of${benchmark_repeats}"; fi
    run_pair_once "$first_ip" "$second_ip" "$results_dir" "$logs_dir" "$stem"
  done
}

read -r -a node_ips <<<"$selected_nodes"
if [[ "${benchmark_node_args[0]:-}" != --nodes ]]; then
  run_pair "${node_ips[0]}" "${node_ips[1]}" "$CAMPAIGN_RESULTS_DIR" "$CAMPAIGN_LOGS_DIR" "$ARTIFACT_FINGERPRINT"
  exit 0
fi

for (( first_index = 0; first_index < ${#node_ips[@]}; first_index++ )); do
  for (( second_index = first_index + 1; second_index < ${#node_ips[@]}; second_index++ )); do
    first_ip="${node_ips[first_index]}"
    second_ip="${node_ips[second_index]}"
    pair="${first_ip}--${second_ip}"
    pair_fingerprint="$(printf '%s\n' "$ARTIFACT_FINGERPRINT" "$first_ip" "$second_ip" | sha256sum | awk '{print $1}')"
    run_pair "$first_ip" "$second_ip" \
      "$CAMPAIGN_RESULTS_DIR/pairs/$pair" "$CAMPAIGN_LOGS_DIR/pairs/$pair" "$pair_fingerprint"
  done
done
