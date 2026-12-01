# DGX Spark LLM Serving Benchmark

This repository contains a client-side benchmarking harness for LLM serving on
DGX Spark. It drives a vLLM OpenAI-compatible server, measures streaming latency
and throughput, optionally samples power and vLLM Prometheus metrics, and writes
CSV/JSON outputs that can be plotted for single-node, dual-node tensor parallel,
and dual-node pipeline parallel experiments.

The default request path is the vLLM completions endpoint (`/v1/completions`).
Requests are streaming, greedy requests with `max_tokens == min_tokens`,
`ignore_eos: true`, and `temperature: 0.0` so output length is controlled by the
workload definition. The client asks vLLM for delta token IDs and final usage,
counts exact output tokens rather than HTTP/SSE chunks, and accepts a request as
successful only when the stream ends cleanly with the requested token count.

For the setup, preflight, and full-suite command sequence, follow the
[campaign runbook](docs/campaign-runbook.md). It links to the detailed
[cluster setup](docs/cluster-setup.md) and
[RDMA readiness checks](docs/rdma-readiness.md).
For per-model launch requirements, see the
[model run special cases](docs/model-run-special-cases.md).
For disconnected installation and model runs, see the
[offline bundle guide](offline/README.md).

## Quick Start

Run these commands from the repository root.

1. Create and activate an isolated Python 3.12-or-newer environment, then
   install the exact release dependency closure:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
export PYTHONNOUSERSITE=1
python -m pip install --upgrade pip
python -m pip install -r requirements.lock
```

`requirements.txt` lists the direct client dependencies; `requirements.lock`
is the authoritative, fully pinned transitive environment for final runs.
Keep `PYTHONNOUSERSITE=1` set so packages from a user-site installation cannot
silently enter the benchmark process.

2. Check the locked client environment and local tools:

```bash
python scripts/check_environment.py
python -m bench.run_benchmark --help
python plotting/plot_results.py --help
python -m unittest discover -s tests -v
```

The unit suite uses local fixtures and mocked external commands. It does not
start benchmark containers or require a GPU or sudo. Docker launchers and
campaign scripts require access to Docker's GPU runtime and a writable
Hugging Face cache on each participating node.

Validate the default campaign definition before starting GPU work.

```bash
PLAN_ONLY=1 scripts/run_job.sh
```

Plan mode performs no hardware operations. It checks the isolated environment,
campaign options, model/config matrix, revisions, workload bounds, and expected
result rectangle. The shipped matrix has 16 checkpoints and 47
model/configuration pairs. Six concurrencies (1 4 8 16 32 64) and
`REPEATS=3` schedule 132 server launches and 792 measurement windows (see
[Replicates and statistics](#replicates-and-statistics)).

Before running a Docker-backed model command, confirm that each participating
node has a writable cache with at least 200 GB free. The default is
`$HOME/.cache/huggingface-$UID`. Cache-using script entry points source
`scripts/connectx_env.sh`, which loads `.env` and sets this default. No cache
variable needs to be set for the default location. Scripts check
create/read/delete access as the host user and inside the pinned container
image. The check reports the effective UID:GID and cache directory owner and
mode when access fails. Scripts do not change cache ownership.

If the default cache belongs to another account or has insufficient space, set
`HF_CACHE` in the repo-local `.env` on each node. Use a directory owned by the
account running the benchmark. Use a writable local scratch path when the home
filesystem lacks 200 GB. Each Ray node uses a separate cache.
Launch preflights reclaim clean Hugging Face file pages without elevated
access when memory is low and sufficient reclaimable memory is available.
Host-wide cache flushing is disabled. Remove `DROP_CACHES=1` from existing
shell environments and `.env` files; entrypoints reject this obsolete option.
Docker commands require permission to access the Docker daemon. Put `HF_TOKEN`
in `.env` on the head node for gated models and run `chmod 600 .env` after
adding the token.

3. Start a vLLM server. If you are using the included Docker launcher on one
   Spark node, run this in one terminal:

```bash
export MODEL=Qwen/Qwen3-8B
export REVISION=b968826d9c46dd6066d109eabc6255188de91218
# export HF_TOKEN=...    # only needed for gated Hugging Face models
# HF_HUB_OFFLINE=0 permits this exploratory launch to fetch that exact revision.
# Full campaigns acquire each pinned model group just before serving it.
HF_HUB_OFFLINE=0 scripts/launch_server.sh single
```

The launch command stays in the foreground while vLLM is running. If you already
have a vLLM-compatible server, skip the launcher and use its URL as `BASE_URL` or
`--base-url`.

The launcher defaults to `--generation-config vllm`, so model-repository
`generation_config.json` defaults cannot silently change the explicit greedy
request settings. Override `GENERATION_CONFIG` only when that difference is
intentional.

`scripts/run_job.sh` acquires the selected pinned model group immediately before
its canary or measurement runs. Direct `scripts/run_models.sh` calls acquire
one selected model before launch. Both use the same head-node acquisition;
dual-node runs mirror to the worker. `run_job.sh` acquires once per model group
and applies the campaign's existing purge behavior.

4. In another terminal, run a short smoke test:

```bash
source .venv/bin/activate
python -m bench.run_benchmark \
  --config configs/smoke.yaml \
  --config-label smoke \
  --base-url http://127.0.0.1:8000
```

`configs/smoke.yaml` is intentionally small and tokenizer-free. It is for
checking connectivity and output files, not for paper-quality measurements.

5. Run a real single-node sweep for one model (the full campaign does this
   per model automatically and deletes the weights afterwards; see
   [Final unattended campaign](#final-unattended-campaign)):

```bash
export MODEL_LABELS=llama3.1-8b
CANARY_ONLY=1 scripts/run_models.sh single
CONCURRENCIES="1 4 8 16 32 64" REPEATS=1 \
scripts/run_models.sh single
MODEL_LABELS=llama3.1-8b scripts/purge_model_cache.sh
```

The purge wrapper also prunes detached revisions, incomplete downloads, and
unreferenced shared blobs by default. Set `PURGE_CACHE_GARBAGE=0` to skip that
pruning while removing the selected model snapshots.

The full config requires cryptographic launch provenance. Use
`run_models.sh`, which computes it from the actual pinned launch policy;
`run_all.sh` alone is intended for an already identified server and cannot
invent that provenance. The wrapper safely replaces the exploratory server
from the smoke step.

6. Plot the sweep:

```bash
python plotting/plot_results.py --format both
```

This uses `OUT_DIR` when exported or the current UTC-dated default. Pass a
campaign directory or its `index.csv` to plot an older or explicitly named run.

## Repository Layout

```text
bench/
  config.py        experiment configuration and YAML loading
  workload.py      synthetic token-length prompts and JSONL trace loading
  client.py        one async streaming request with timing capture
  monitors.py      background power sampler and vLLM metrics scraper
  server_info.py   served-model capacity and launch configuration capture
  runner.py        closed-loop and open-loop load generation
  metrics.py       percentile aggregation, throughput, goodput, energy
  provenance.py    source, environment, experiment, and deployment fingerprints
  release_contracts.py serving-policy and result-release validation
  artifacts.py     index schema, row validation, and artifact publication
  run_benchmark.py command line entry for one measurement point
configs/
  smoke.yaml       short connectivity test
  experiment.yaml  default full benchmark settings
  models.yaml      model matrix for the multi-model sweep
baselines/         earlier campaigns kept for comparison (see baselines/README.md)
scripts/
  check_environment.py         validate the isolated, fully locked client
  validate_campaign.py         plan/verify the exact publication result grid
  validate_microbench.py       validate interconnect artifacts
  campaign/
    plan.py                    validate campaign YAML and build the expected grid
    manifest.py                hash artifacts and write the sealed manifest
  contracts/
    dependency_lock.py         exact dependency pins and normalized package names
  activate.sh                 source the client virtual environment and shared node settings
  load_env.sh                 source offline defaults and a repo-local .env for script entrypoints
  connectx_env.sh             shared ConnectX and container settings; loads .env
  verify_connectx.sh          local IPv4 interface and RDMA checks
  preflight.sh                sequential readiness checks, forced canary, and cache purge
  start_ray.sh                start a Ray head, join a worker, or stop the local container
  cluster_runtime_fingerprint.py discover Ray GPU nodes and verify shared runtime settings
  cluster_setup_differences.py save setup differences in a dedicated JSONL log
  launch_server.sh            start vLLM with the selected tensor and pipeline sizes
  hardware_smoke.sh           15-minute end-to-end single-node pipeline check
  ray_allreduce_bench.sh      no-SSH Ray/NCCL all-reduce check (RDMA gate)
  interconnect_extra_bench.sh no-SSH all-reduce + send/recv microbench
  run_all.sh                  sweep a concurrency list for one config
  run_models.sh               pinned multi-model launch/canary/sweep wrapper
  run_job.sh                  resumable unattended campaign, one model at a time
  campaign_schedule.py        per-model replicate schedule for run_job.sh
  models_for_config.py        select models.yaml entries for a serving config
  predownload.sh              acquire pinned snapshots into the head cache
  hf_snapshot_size.py         exact bytes a pinned snapshot still needs
  mirror_worker_cache.sh      copy pinned snapshots to the worker over Ray
  purge_model_cache.sh            operator entry point; selects repos and manages Docker/Ray
  purge_model_cache_container.py  cache implementation; runs in head container and Ray worker task
  variance_report.py          replicate statistics and pairwise Welch intervals
  audit_nccl_transport.py     which NCCL transport each dual launch used
  compare_campaigns.py        compare a campaign with a baseline index
  pack_raw.sh                 archive raw telemetry for storage outside git
plotting/
  plot_results.py             generate figures from a campaign directory or index
  plot_trends.py              cross-model trend figures (metadata from models.yaml)
  plot_interconnect.py        all-reduce and send/recv latency/bandwidth by transport
docs/
  campaign-runbook.md        end-to-end setup, preflight, and full campaign
  cluster-setup.md            Ray cluster setup and local network requirements
tests/                        standard-library regression tests for release paths
requirements.txt              Python client and plotting dependencies
requirements.lock             exact direct and transitive release environment
```

`bench.run_benchmark` sequences each measurement. `bench.artifacts` validates
and publishes index rows. `bench.provenance` computes source and runtime
fingerprints. `bench.release_contracts` supplies the serving-policy and result
checks used during both measurement and campaign verification. The campaign
CLI delegates YAML and grid validation to `scripts.campaign.plan`, artifact
sealing to `scripts.campaign.manifest`, and dependency pins to
`scripts.contracts.dependency_lock`. Direct command paths and result paths are
unchanged.

## Prerequisites

Client-side requirements:

- Python 3.12 or newer in a real virtual environment, with user-site packages
  disabled.
- The exact direct and transitive packages from `requirements.lock` for final
  results. Use `requirements.txt` only when intentionally developing or
  refreshing the lock.
- Network access from the benchmark client to the vLLM server and its `/metrics`
  endpoint.
- A Hugging Face tokenizer matching the served model for exact input lengths.
  Without a tokenizer, prompts fall back to repeated words and input lengths are
  approximate.

Server-side requirements for the included scripts:

- Docker with NVIDIA GPU runtime support.
- Permission to run `docker` as the current user.
- The vLLM container image. The launcher defaults to the immutable NGC
  `26.09-py3` digest recorded in `scripts/connectx_env.sh`: vLLM 0.29.0, CUDA
  13.4.1, NCCL 2.31.2, and the HPC-X NCCL RDMA plugin. Keep the image digest
  fixed within a comparable campaign. The baselines used `26.04-py3` (vLLM
  0.19.0), which does not support several checkpoints in the current matrix.
- Ray `RAY_VERSION` (2.56.1, the release vLLM 0.29.0 is tested against),
  installed into both containers by `scripts/start_ray.sh`; the image does not
  bundle Ray. `scripts/ray-runtime-constraints.txt` pins its dependencies to
  the latest complete package snapshot recorded for both nodes. Update the
  image, Ray version, and constraints together.
- Hugging Face access for the selected model, usually through `HF_TOKEN`.
- For dual-node runs: working name resolution or IP configuration for both
  nodes, a ConnectX interface, and matching access to the vLLM image on both
  nodes.
- For RDMA (the default transport): RoCEv2 enabled on the ConnectX ports of
  both nodes. `ibdev2netdev` lists one RDMA device per port. Set
  `NCCL_IB_DISABLE=1` for the TCP-socket fallback. The full setup and
  pre-flight sequence is in [docs/cluster-setup.md](docs/cluster-setup.md).

The sysadmin must provision Docker daemon access for the benchmark account
on each node before repository setup. For a group-controlled Docker socket,
the sysadmin adds the account to the `docker` group. Log in again after the
group change. Verify access as the benchmark account with `docker info`.
The launchers use the host Docker daemon with GPU devices, host networking,
host IPC, and RDMA devices. Rootless Docker compatibility is unverified.
See [administrator prerequisites](docs/cluster-setup.md#administrator-prerequisites).

## Configuration

The main experiment configuration is `configs/experiment.yaml`. Its fields:

- `base_url`: vLLM server URL, for example `http://127.0.0.1:8000`.
- `endpoint`: default `/v1/completions`.
- `model`: served model name. Leave empty to query `/v1/models`.
- `model_revision`: exact 40-hex Hugging Face commit used by the server. The
  multi-model wrapper fills this from `configs/models.yaml`.
- `api_key`: bearer token sent in the `Authorization` header. The vLLM default
  is usually `EMPTY`. Its value is redacted from resolved configurations,
  summaries, fingerprints, and publication artifacts.
- `tokenizer`: Hugging Face tokenizer id or local path. Set to `""` only for
  quick approximate checks.
- `tokenizer_revision`: exact 40-hex tokenizer commit. It defaults to
  `model_revision` when the tokenizer and model repo are the same.
- `serving_fingerprint`: 64-hex SHA-256 of the material serving policy. Do not
  invent this value; `run_models.sh` derives it from the selected config,
  pinned image/revisions, and launch/network policy.
- `use_token_ids`: when true, send exact token-id prompts built with the
  tokenizer.
- `buckets`: weighted synthetic workload buckets with `input_len`,
  `output_len`, and `weight`.
- `trace_path`: optional JSONL trace that replaces `buckets`. A relative path
  is resolved from the experiment YAML's directory, and the file's SHA-256 is
  recorded as `trace_sha256`; changing trace contents therefore changes the
  experiment identity even when the filename is unchanged.
- `seed`: random seed for workload ordering and synthetic prompt slices.
- `balanced_workload`: when true (the default), use smooth weighted scheduling
  for buckets and shuffled without-replacement epochs for traces. This keeps
  short measurement slices close to the configured request mix.
- `mode`: `closed` for fixed concurrency or `open` for Poisson arrivals.
- `concurrency`: number of closed-loop workers.
- `qps`: offered request rate for open-loop mode.
- `max_inflight`: hard open-loop cap on concurrently in-flight client tasks.
  An arrival that finds the cap full is recorded as a client overload failure
  instead of waiting in a hidden client-side queue and creating coordinated
  omission.
- `warmup_s`, `measure_s`, and `cooldown_s`: one continuous load phase.
  `warmup_s` and `cooldown_s` are minimums. In closed-loop mode the measurement
  window does not open until the configured warmup has elapsed and every worker
  has completed its initial request. After the nominal cooldown, replacement
  load continues until every request started in the measurement window has
  finished; only the remaining replacement requests then drain. The summary
  records the actual boundary extensions.
- `min_window_requests`, `window_extension_step_s`, `max_measure_s`: the
  minimum-sample stopping rule (closed loop only; `0` disables it). With it,
  `measure_s` is the minimum window: while fewer than `min_window_requests`
  requests have started inside it, the window end moves out in
  `window_extension_step_s` steps, never past `max_measure_s`. The rule looks
  only at how many requests started, never at their latency, so it does not
  bias the percentiles. The index records `configured_measure_s` and
  `measure_extension_s` beside the actual `measure_s`.
- `request_timeout_s`: per-request HTTP timeout, including queueing and stream
  drain. Keep it well above the worst-case E2E at the highest load in the
  sweep, or slow-but-successful requests are counted as failures; the shipped
  full-run value is `14400` seconds.
- `ttft_slo_s`, `itl_slo_s`, and `itl_slo_s2`: service-level objectives used for
  goodput. Both ITL tiers are scored against the same TTFT bound: `itl_slo_s` is
  the strict interactive target and `itl_slo_s2` a looser tier, giving two
  goodput columns (`goodput_rps`, `goodput_itl2_rps`). A model can have zero
  strict goodput when its measured TTFT or ITL exceeds the configured bound.
  Compare both goodput columns against the stated SLOs.
- `power_backend`: `none`, `nvidia_smi`, `sysfs`, or `tegrastats`.
- `power_sysfs_path`, `power_rails`, and `power_interval_ms`: backend-specific
  power sampling settings.
- `scrape_vllm_metrics`: whether to sample vLLM Prometheus metrics.
- `require_power_data` and `require_vllm_metrics_data`: fail a paper run rather
  than write a result when the requested GPU-power coverage or the required
  request-running/waiting, KV-usage, prompt/generation-token, or preemption
  metrics are missing or too sparse. They are enabled in
  `configs/experiment.yaml` and disabled for the smoke config.
- `require_zero_request_failures` and `min_successful_requests`: reject a
  measurement point before publication when any request fails or when fewer
  than the required number of successful requests were collected. The shipped
  paper config requires zero failures and at least 20 successes per point;
  the smoke config keeps these gates diagnostic-friendly.
- `require_provenance`: require exact 40-hex model/tokenizer revisions and a
  64-hex serving-policy fingerprint before any measurement begins. It is
  enabled in `configs/experiment.yaml`, false by default, and intentionally
  absent from the smoke config. `run_models.sh` supplies and validates all
  three values for full sweeps.
- `config_label`: label written to outputs, such as `single`, `tp2`, or `pp2`.
- `model_label`: short model slug used in indexes, plots, and explicit
  multi-model run tags. If empty, it is derived from the served model name.
- `server_log`: optional captured vLLM stdout log. When present, the benchmark
  parses deployment facts such as per-worker weight/KV memory and vLLM's logged
  maximum concurrency.
- `collect_hf_metadata`: when true, query Hugging Face after the measurement for
  optional full-checkpoint weight/KV estimates. It is false by default so smoke
  and release runs do not depend on post-measurement network metadata lookups.
- Campaign output paths are selected with `OUT_DIR`, not in the experiment
  YAML. New benchmark runs without `OUT_DIR` select the next available
  `results/benchmark-<UTC-date>-001` path. Later runs use the next available
  sequence number.
- `run_note`: free-form note preserved in the resolved configuration block.

Each full result records methodology `steady-exact-v4`, the YAML and harness
hashes, the git commit, model/tokenizer revisions, a serving-policy
fingerprint, an experiment fingerprint, and the independent `repeat_id`.
These fields prevent rows produced by different code, launch settings, or
measurement definitions from being mistaken for replicates.
The wrapper also writes the canonical launch policy as an immutable
`serving_policy_*.json` artifact. Its serving fingerprint covers the immutable
image and model/tokenizer revisions plus material launch choices such as
dtype/quantization, context and KV budget, prefix/generation policy,
compilation-cache policy, and distributed layout, as well as the recorded
runtime identity. The benchmark validates that policy against the requested
point before measurement and links its hash from the summary and index.

Common script environment variables:

Every script entrypoint sources `scripts/load_env.sh`, which loads a repo-local
`.env` file if it exists, so these can be saved there instead of exported in
every shell session. `.env` is ignored by git because it may contain `HF_TOKEN`.
Standard dotenv precedence applies: values already exported by the caller,
such as `export CONCURRENCIES="1"`, and one-shot command assignments win over
`.env`; `.env` only supplies values the environment did not already set. It is
loaded once per process tree (guarded by `DGX_SPARK_ENV_LOADED`), so child
scripts keep the explicit per-model values selected by `run_models.sh`.

Defaults in `.env` may still use shell parameter expansion, for example:

```bash
export CONCURRENCIES="${CONCURRENCIES:-1 4 8 16 32 64}"
```

Set `ENV_FILE=/path/to/another.env` to load a different environment file for a
script invocation.

```bash
export MODEL=Qwen/Qwen3-8B
export REVISION=b968826d9c46dd6066d109eabc6255188de91218
# For a manually driven run_all.sh, use the corresponding benchmark name:
export MODEL_REVISION="$REVISION"
export PORT=8000
export DTYPE=auto
export MAXLEN=8704
# Optional shared serving target for campaigns and direct launches:
# export GPU_UTIL=0.80        # default; overrides gpu_util_default in models.yaml
# export PREFIX_CACHING=1     # prefix caching is OFF by default: cache hits on
#                             # repeated synthetic prompts skipped up to a third
#                             # of prefill work in some models but not others
# export GENERATION_CONFIG=vllm  # default: use request sampling settings rather
#                                # than model-repository generation defaults
# export FLASHINFER_AUTOTUNE=1   # autotune is OFF by default in every config:
#                                # vLLM 0.29.0 deadlocks pp2 startup while tuning
#                                # (see Troubleshooting)
# export QUANT=fp8
# export TOKENIZER=Qwen/Qwen3-8B
# export TOKENIZER_REVISION="$REVISION"
# export TRUST_REMOTE_CODE=1
export VLLM_IMAGE=nvcr.io/nvidia/vllm@sha256:557747337846eecf34486866f3d992383c6f8af869fdb0e365b5093fcaee02c2
export VLLM_CONTAINER=vllm-spark
export HF_TOKEN=...
# Optional HF_CACHE override. The default is "$HOME/.cache/huggingface-$UID".
# export HF_CACHE="/path/to/writable/huggingface-cache"
# Optional DNS passed to Docker launch/Ray containers. Unset/empty uses
# Docker's host-derived resolver, which is the default.
# export CONTAINER_DNS=8.8.8.8
# Optional download-only override; defaults to CONTAINER_DNS.
# export DOWNLOAD_DNS=8.8.8.8
# NCCL selects RDMA devices automatically when NCCL_IB_HCA is empty.
# Set NCCL_IB_HCA separately on each host when device names differ.
# export NCCL_IB_HCA="rocep1s0f0,roceP2p1s0f0"
# export NCCL_IB_DISABLE=1   # TCP-socket fallback
# Per-channel transport evidence in every dual-node server log (the
# connectx_env.sh default; read by run_models.sh and audit_nccl_transport.py).
# export NCCL_DEBUG=INFO
# export NCCL_DEBUG_SUBSYS=INIT,NET
export BASE_URL=http://127.0.0.1:8000
# Optional prefix for auto-generated benchmark campaign directories.
# export CAMPAIGN_NAME=rdma-v4-paper
# Optional. Set the complete campaign output path, such as:
# export OUT_DIR=results/rdma-v4-paper-2026-11-12
export CONFIG_YAML=configs/experiment.yaml
export CONCURRENCIES="${CONCURRENCIES:-1 4 8 16 32 64}"
export REPEATS="${REPEATS:-3}"
# unset defers to the YAML's power_backend; an override must still satisfy
# require_power_data (the full config therefore cannot use "none")
# export POWER_BACKEND=nvidia_smi
export MODELS_YAML=configs/models.yaml
export READY_TIMEOUT=1800
# Seconds of startup with nothing new in the server log but engine heartbeats
# before run_models.sh declares the launch hung (0 disables).
# export READY_STALL_TIMEOUT=900
# Installed into Ray containers by start_ray.sh. Keep it aligned with
# scripts/ray-runtime-constraints.txt and VLLM_IMAGE.
export RAY_VERSION=2.56.1
# Work around a serialization failure in the pinned PyTorch build's
# AOTAutograd disk cache while leaving graph compilation itself enabled.
export TORCHINDUCTOR_AUTOGRAD_CACHE=0
# Final campaigns automatically prefer the repo's .venv. Set these explicitly
# for manually driven commands as well.
export PYTHON="$PWD/.venv/bin/python"
export PYTHONNOUSERSITE=1
```

`CONTAINER_DNS` affects container DNS only, not host resolution. Leave it empty
when Docker's host-derived resolver works; an explicit public resolver may be
blocked on managed networks. `DOWNLOAD_DNS` is useful when the
model-acquisition container needs a resolver different from the serving/Ray
containers.

Do not put an arbitrary `SERVING_FINGERPRINT` in `.env` to satisfy the full
config. It must be the SHA-256 hash of the server's actual launch policy;
`run_models.sh` computes and forwards it together with the pinned revisions.

Ray supplies node membership. Workers join the selected head using its
`host:port` address. Set `RAY_NODE_IP` to select each host's local IPv4 address
on multihomed networks. `CX_IFACE`, `NCCL_SOCKET_IFNAME`, and
`GLOO_SOCKET_IFNAME` optionally select local interfaces. See the
[cluster setup guide](docs/cluster-setup.md).

## Running Single-Node Benchmarks

Start vLLM on the serving node:

```bash
MODEL=Qwen/Qwen3-8B \
REVISION=b968826d9c46dd6066d109eabc6255188de91218 \
scripts/launch_server.sh single
```

For an exploratory launch `REVISION` may be omitted. For results you intend to
compare, pin the exact model commit as above (and `TOKENIZER_REVISION` when an
explicit tokenizer repo differs), but revisions alone are not sufficient
provenance. `scripts/run_models.sh` supplies them from `configs/models.yaml`
and hashes the complete launch policy automatically; it is the recommended
paper workflow.

`MAXLEN` is passed to vLLM as `--max-model-len`, which counts prompt tokens plus
generated tokens. The default full workload needs at least `8704` because its
largest request is `8192` input tokens and `512` output tokens. The launcher
defaults to `8704`; if you lower it, also lower the largest workload bucket.

On Grace unified memory, clean page cache can make `MemFree` smaller than
`MemAvailable`. The server memory preflight attempts to reclaim clean Hugging
Face file pages with `posix_fadvise` when `MemAvailable` covers the target plus
its 2 GiB reserve. It checks the `GPU_UTIL x MemTotal` threshold and stops the
launch if memory remains insufficient. It does not flush unrelated host cache.
Reclamation is advisory and does not guarantee enough free memory.

This procedure differs from revisions that flushed host-wide page cache
before each model launch. Use a fresh campaign output directory after this
change. Preserve the source revision and server logs when comparing runs
across these procedures.

Run one manual diagnostic point. The smoke config deliberately does not claim
paper provenance:

```bash
python -m bench.run_benchmark \
  --config configs/smoke.yaml \
  --config-label single \
  --mode closed \
  --concurrency 1 \
  --base-url http://127.0.0.1:8000
```

Run the provenance-complete full closed-loop sweep through the model wrapper:

```bash
CONCURRENCIES="1 4 8 16 32 64" \
scripts/run_models.sh single
```

Run a diagnostic against a remote or separately managed vLLM server:

```bash
BASE_URL=http://spark-node.example.com:8000 \
CONFIG_YAML=configs/smoke.yaml CONCURRENCIES=1 REPEATS=1 \
scripts/run_all.sh single
```

When you already know the served model or want stable plot labels, pass
`MODEL`, `MODEL_REVISION`, `MODEL_LABEL`, `TOKENIZER`, `TOKENIZER_REVISION`,
`TRUST_REMOTE_CODE` (for models that ship custom code), and optionally
`SERVER_LOG` and a genuine `SERVING_FINGERPRINT` through the environment.
`run_all.sh` forwards those to
`bench.run_benchmark`; if `MODEL` is unset, the benchmark resolves the served
name from `/v1/models`. A manually managed full run must use the same exact
revisions as the server and a 64-hex fingerprint derived from its complete
launch policy. Prefer `run_models.sh`; never use a placeholder hash merely to
pass validation.

Run an open-loop Poisson diagnostic:

```bash
python -m bench.run_benchmark \
  --config configs/smoke.yaml \
  --config-label single-open \
  --mode open \
  --qps 4.0 \
  --base-url http://127.0.0.1:8000
```

Command-line flags override the YAML for that run. Useful overrides include
`--model`, `--model-revision`, `--model-label`, `--server-log`, `--tokenizer`,
`--tokenizer-revision`, `--serving-fingerprint`, `--repeat-id`,
`--trust-remote-code`, `--mode`, `--concurrency`, `--qps`, `--measure-s`,
`--warmup-s`, `--cooldown-s`, `--base-url`, `--out-dir`, `--power-backend`,
`--collect-hf-metadata`, and `--no-hf-metadata`.

The benchmark log prints `point=<value>` for the x-axis load value being
measured. In `closed` mode, `point` is the fixed concurrency. In `open` mode,
`point` is the target `qps`.

## Running Distributed Benchmarks

A DGX Spark Ray cluster can contain one head and any number of workers. Start
the head and join each worker from its own host.

```bash
# Head. Replace the example with its reachable IPv4 address.
RAY_NODE_IP=192.0.2.10 scripts/start_ray.sh head

# Each worker
scripts/start_ray.sh worker 192.0.2.10:6379
```

Separate head addresses allow independent clusters on disjoint hosts. See the
[four-host example](docs/cluster-setup.md#run-two-clusters-concurrently).
Use `CAMPAIGN_CONFIGS=single` for a head-only Ray campaign, or
`SINGLE_NODE_ONLY=1` for a standalone campaign.

The labels `tpN`, `ppN`, and `tpNppM` set vLLM's tensor and pipeline
parallel sizes. For example, `tp2pp2` passes `--tensor-parallel-size 2` and
`--pipeline-parallel-size 2` and requires four live Ray GPU nodes. A campaign
requires exactly TP × PP Ray GPU nodes for every distributed configuration.
Add the labels to the relevant model entries in `configs/models.yaml` or
select a custom matrix with `MODELS_YAML`. For example, with a matrix that
contains `tp4` and `pp4`:

```bash
MODELS_YAML=/path/to/four-spark-models.yaml CAMPAIGN_CONFIGS='tp4 pp4' \
  PLAN_ONLY=1 scripts/run_job.sh
```

`DROP_CACHES=1` is unsupported. Ray startup performs no host-wide cache flush.

Direct `run_models.sh` launches acquire each selected pinned snapshot on the
head before launch and mirror it to every worker for distributed configurations. Set `MODEL_LABELS`
to select a subset for manual launches.
`run_job.sh` acquires once per model group, mirrors when needed, and applies
the campaign purge policy.

```bash
export MODEL_LABELS="llama3.1-8b"
```

4. Back on the head node, launch and strictly probe each tensor-parallel model,
   without starting the long sweep:

```bash
CANARY_ONLY=1 scripts/run_models.sh tp2
```

5. Run the provenance-complete tensor-parallel sweep:

```bash
CONCURRENCIES="1 4 8 16 32 64" scripts/run_models.sh tp2
```

6. For pipeline parallel serving, keep the Ray cluster running, canary it, then
   run the matching sweep:

```bash
CANARY_ONLY=1 scripts/run_models.sh pp2
CONCURRENCIES="1 4 8 16 32 64" scripts/run_models.sh pp2
```

7. Stop the Ray container on each node when finished:

```bash
scripts/start_ray.sh stop
```

For distributed configurations the launcher runs a preflight over the Ray cluster before
starting `vllm serve`: it reads free memory on every node and fails fast if any
node is below `GPU_UTIL x total`, which is the same bound vLLM enforces per
worker at startup (on Grace unified memory, CUDA free memory tracks the host's
`MemFree`). The preflight attempts clean Hugging Face file-page reclamation
on each node when reclaimable memory covers the target plus its reserve. It
checks every node and stops before measurement if free memory remains below
the target. Without the preflight, the same condition surfaces minutes later
as an `EngineCore failed to start` traceback from a remote Ray worker. If free
memory stays tens of GiB below the target, no process owns the allocation,
`nvidia-smi` lists no processes, and `buff/cache` is small, a killed CUDA
process may have left unified memory allocated in the NVIDIA driver. Dropping
page cache does not recover that memory. Stop the Ray container
(`scripts/start_ray.sh stop`) and ask the sysadmin to inspect the node and
perform any required UVM module reload or reboot before restarting Ray.

Before distributed serving, `run_models.sh` pins one inspection task to
each Ray node with a 90-second deadline. Python, Ray, vLLM, PyTorch, CUDA
runtime versions, normalized `pip freeze` hashes, and shared NCCL/offline/compile
settings must match. Declared images must match, or different local Docker IDs
must have matching image-content fingerprints recorded at Ray startup.

The cluster can contain machines from different manufacturers using the same
chip. Firmware, kernel, Docker version and storage backend, GPU identifiers,
driver, power limits, and clock caps are recorded per node. Differences produce
warnings and do not block experiments. Missing startup inventory produces a
warning. `scripts/start_ray.sh` captures host firmware and Docker facts when
each Ray container starts; containers started without this inventory record it
as unknown. GPU driver, power, and clock values are queried during preflight.
Each Ray runtime check that detects setup differences writes a separate
`results/cluster_setup_differences_<UTC-timestamp>.jsonl` file under the installed
source directory. Records include UTC timestamps, campaign paths, severities,
and per-node values. Normal logs contain a short notice and the file path.
Blocking environment mismatches are recorded in that file.
The NVIDIA GB10 can report its software power limit as `N/A`.
The distributed serving fingerprint includes live Ray node IDs and the
canonical runtime facts. A Ray restart changes membership identity.
Operational failures remain blocking. See the
[compatibility and evidence policy](docs/rdma-readiness.md#cluster-compatibility-policy).

Run the no-SSH Ray/NCCL interconnect microbenchmark from the head while all participating
GPUs are idle. Its completed CSV is written atomically beside the serving
results and is keyed to the exact cluster runtime and benchmark source:

```bash
scripts/ray_allreduce_bench.sh
```

Both interconnect diagnostics measure eight payload sizes per rank:
1 MiB, 32 MiB, 256 MiB, 1 GiB, 4 GiB, 8 GiB, 16 GiB, and 32 GiB.
Each size uses 5 warmup and 20 measured iterations. Each
collective's rank sweep has a 60-minute driver timeout. The
send/recv diagnostic measures sequential ping-pong and reports half the
round-trip time as one-way time. Payloads below 1 MiB and the 8-byte latency
gate are removed. `ALLREDUCE_MAX_8B_LATENCY_S` no longer applies.

NVIDIA's [nccl-tests source](https://github.com/NVIDIA/nccl-tests/blob/master/src/common.cu)
limits the requested maximum by available device memory. NVIDIA's
[Cluster Readiness Engine configuration](https://github.com/NVIDIA/cluster-readiness-engine/blob/main/api/v1alpha1/certification_types.go)
documents 16 GiB by default and 32 GiB for GB200/GB300. The 32 GiB endpoint
here is a benchmark setting. It is not a universal NCCL maximum or a
hardware-validated GB10 limit. Each rank requires a 32 GiB tensor plus
allocator, NCCL, and system memory. An allocation failure fails the sweep;
the drivers do not reduce the maximum or publish an incomplete CSV.
Existing 8 B–1 GiB artifacts retain their original measurement conditions
and do not satisfy the current sweep's completeness check.

The default acceptance floor is 16 GB/s at 1 GiB. The floor is calibrated to
the measured NCCL RDMA plateau of 19.4-23.6 GB/s at 1 GiB on this two-node cluster
(dual-cable ConnectX, 2026-10-12), set ~13% below the lowest healthy run so a
healthy RDMA link passes while the TCP-socket fallback (2.09 GB/s) and a
misrouted path fail. The command fails without publishing an artifact if
the bandwidth threshold is missed. A campaign run over the TCP fallback must
set `ALLREDUCE_MIN_1G_BUSBW_GBPS=1.8` explicitly. The threshold is included in
the artifact fingerprint.

`scripts/interconnect_extra_bench.sh` measures all-reduce and point-to-point
send/recv between the head and first worker in address order. Each row records
the observed NCCL transport. `plotting/plot_interconnect.py` draws both
primitives by transport.

Run both diagnostics against all live Ray GPU nodes, or pass the same list of
two or more distinct Ray-advertised IPv4 addresses to each command.

```bash
export OUT_DIR=results/interconnect-check
scripts/ray_allreduce_bench.sh --nodes all
scripts/interconnect_extra_bench.sh --nodes all

nodes=(192.0.2.11 192.0.2.12 192.0.2.13)
scripts/ray_allreduce_bench.sh --nodes "${nodes[@]}"
scripts/interconnect_extra_bench.sh --nodes "${nodes[@]}"
```

Run the commands on the Ray head with the cluster idle. The selected group can
omit the Ray head. The first selected node in cluster order hosts the NCCL
rendezvous for the group test. The interconnect command measures each selected
pair sequentially and writes separate CSVs and logs under
`$OUT_DIR/results/pairs/` and `$OUT_DIR/logs/pairs/`. A group smaller than the
cluster writes `allreduce_subset_*.csv`. The NCCL diagnostic logs record the
rank addresses. Set the all-reduce acceptance thresholds for the cluster size
and fabric under test. The defaults were calibrated on two nodes.

## Benchmarking Multiple Models

To characterize several models, list them in `configs/models.yaml` and drive them
with `scripts/run_models.sh`. Each entry names a Hugging Face model, a short
`label` used to tag results and plots, the serving configs to run it under
(`single`, `tpN`, `ppN`, or `tpNppM`), and `revision`, plus optional `max_model_len`,
`quant`, `tokenizer`, `tokenizer_revision`, and `trust_remote_code`. The
shipped paper matrix pins every active model to an
immutable commit. `gpu_util_default` in `configs/models.yaml` sets the run-wide
machine memory target, defaulting to `0.80`. Set `GPU_UTIL` to override that
target for planning, validation, and every serving launch. The resolved value
is recorded in serving fingerprints and implicit campaign identity. Use the
same value and `OUT_DIR` when resuming a campaign. Every model and serving
config receives one shared value. The
launcher passes it to `vllm serve` as `--gpu-memory-utilization` and uses the
same value for its free-memory preflight. A 0.80 setting targets 102.4 GB on a
nominal 128 GB node. The vLLM setting is a per-instance limit, as documented
in the [vLLM CacheConfig reference](https://docs.vllm.ai/en/v0.29.0/api/vllm/config/cache/).
The campaign uses one serving instance per node at a time, so reserve each node
for campaign workloads. This setting does not limit aggregate use by unrelated
concurrent processes. Per-model `gpu_util` settings are rejected. Set `GPU_UTIL`
when a campaign needs a different shared target.
The tokenizer id and revision are passed to both vLLM and the client so exact
token-ID prompts match the served tokenizer. A model whose weights plus KV
cache exceed one GB10 requires a distributed configuration supported by
the checkpoint.

`run_models.sh` takes one serving config at a time. It selects the models that
request that config and checks host cache access before loading the pinned
tokenizer. Single-node launches can download a pinned model revision through
vLLM. Distributed launches check the pinned snapshot on every serving node before
starting vLLM. Each path tears down any stale
server before launch. Readiness requires both the expected `/v1/models` id and a strict
streaming probe with delta token IDs, matching final usage,
`finish_reason: length`, and `[DONE]`; an old or merely HTTP-ready server cannot
pass. The wrapper then runs the concurrency sweep tagged with the model label
and tears the server down before the next model. Each launch writes a new,
never-overwritten log named
`OUT_DIR/logs/server_<label>_<config>_<fingerprint-prefix>_<UTC>_pid<PID>.log`
and an immutable
`OUT_DIR/results/serving_policy_<label>_<config>_<fingerprint>.json`. The log
is passed to the benchmark so exact per-worker memory, max-concurrency, and
other capacity figures are captured; the policy makes the launch inputs and
runtime identity independently inspectable.

```bash
# run_models.sh acquires each selected model immediately before launch.

# Launch/probe/tear down every single-node model without starting a sweep.
CANARY_ONLY=1 scripts/run_models.sh single
# Or target an exact space-separated label allowlist.
CANARY_ONLY=1 MODEL_LABELS='llama3.1-8b-fp8' scripts/run_models.sh single

# Single-node models (no Ray). Launches and removes a container per model.
CONCURRENCIES="1 4 8 16 32 64" scripts/run_models.sh single

# Dual-node models. Start Ray on both nodes first; run_models.sh then cycles
# only the vLLM serve process between models and leaves the Ray cluster up.
scripts/start_ray.sh head
scripts/start_ray.sh worker 192.0.2.10:6379
# Each node has its own HF cache, and the worker cannot reach huggingface.co.
# run_models.sh acquires on the selected head and mirrors to the worker.
CANARY_ONLY=1 scripts/run_models.sh tp2         # validate every distributed launch
CANARY_ONLY=1 scripts/run_models.sh pp2
scripts/run_models.sh tp2
scripts/run_models.sh pp2
# Single-node serving inside the running Ray head container.
SINGLE_CONTAINER=ray scripts/run_models.sh single
# One replicate on a fresh launch, and a status query that launches nothing.
REPEATS=3 ONLY_REPEAT=2 MODEL_LABELS=llama3.1-8b scripts/run_models.sh tp2 --skip-done
STATUS_ONLY=1 REPEATS=3 MODEL_LABELS=llama3.1-8b scripts/run_models.sh tp2
# Free the disk once a model is done (both nodes; DRY_RUN=1 to preview).
MODEL_LABELS=llama3.1-8b scripts/purge_model_cache.sh
scripts/start_ray.sh stop                      # on each node when finished

# Rerun a sweep that failed partway without repeating finished work. Consults
# OUT_DIR/results/index.csv and skips only structurally complete, compatible
# (repeat, concurrency) windows for the same model, config, methodology, YAML,
# harness, client runtime,
# serving policy, and observed live deployment. A fully covered model never
# launches; a partial sweep rechecks the new server before resuming gaps.
scripts/run_models.sh single --skip-done       # or SKIP_DONE=1
```

### Solo campaign

Set `SINGLE_NODE_ONLY=1` to run the serial preflight and campaign on the local
host without starting or querying Ray. The serving
container uses a `-solo` name suffix and the benchmark client uses
`127.0.0.1`. Local GPU, cache, model, power, metrics, and quality checks remain
active. Dual-only ConnectX and interconnect stages report `SKIP`.

```bash
# Run local readiness, single-config canaries, measurements, and finalization.
SINGLE_NODE_ONLY=1 scripts/run_preflight_then_benchmark.sh

# Restrict the campaign to selected labels. Mixed selections report labels
# that have no single-node configuration and omit those labels from the grid.
SINGLE_NODE_ONLY=1 CAMPAIGN_LABELS='llama3.1-8b qwen3.6-27b' \
  scripts/run_job.sh

# Select single explicitly. Solo mode rejects tp2 and pp2 before acquisition.
SINGLE_NODE_ONLY=1 CAMPAIGN_CONFIGS=single scripts/run_job.sh
```

Solo downloads use the configured local Hugging Face cache and retain online
Hub access by default. `HF_HUB_OFFLINE=1` requires each selected revision to
already exist in that cache. Acquisition, serving, and purge use the local
host only. `PURGE_WORKER=1` is invalid in solo mode.

Solo resume identity includes the local hostname, one-GPU runtime facts,
standalone serving choice, workload inputs, and selected model/config grid.
Resume the same `OUT_DIR` on the same host with matching inputs. A solo
campaign writes `results/inputs/local_execution.json` and a schema-version-3
manifest. Ray campaigns record the live cluster runtime fingerprint.

Each repeat/concurrency measurement is handled independently. If a point
fails, `run_all.sh` records its model, revision, node scope, concurrency,
return code, result directory, and server log. When `MODEL` is set, it checks
that the expected model remains served before starting another point. A
missing or unhealthy server stops the sweep. After safe points finish, the
command returns a failure status and leaves the campaign partial. `run_job.sh`
continues to independent model/configuration work while Ray and shared cache
state remain healthy. Invalid resume state, failed resource preflight, loss of
Ray, or a failed cache purge stops the campaign. Rerun the same `OUT_DIR` with
`--skip-done` to fill missing points.

### Final unattended campaign

`OUT_DIR` selects a campaign prefix or a complete campaign path. A bare name
such as `OUT_DIR=rdma-v4-paper` selects the next unused path matching
`results/rdma-v4-paper-benchmark-<UTC-date>-NNN`, beginning at `-001`. With no
`OUT_DIR`, `run_job.sh` selects the next unused
`results/benchmark-<UTC-date>-NNN` path. `CAMPAIGN_NAME=rdma-v4-paper` adds the
same prefix when `OUT_DIR` is unset. A bare name already ending in a valid
campaign date, with an optional sequence number, identifies that directory
under `results/` in dual-node mode. With `SINGLE_NODE_ONLY=1`, `solo-` prefixes
implicit campaign names and bare `OUT_DIR` names, including dated names.
Complete `OUT_DIR` paths remain unchanged.
A relative path with a directory component or an absolute path is used as
given, including paths used to resume existing campaigns. `PLAN_ONLY=1` prints
the selected path without creating it.

New campaigns store result artifacts in `OUT_DIR/results/`, figures and tables
in `OUT_DIR/figs/`, and logs in `OUT_DIR/logs/`. Plotting accepts a campaign
directory or an explicit `index.csv` path. When `--out` is omitted, figures and
tables go under `OUT_DIR/figs/`. The campaign manifest records the campaign
name, date when present in the directory name, and resolved absolute path.
Each campaign invocation also saves a read-only system inventory JSON under
`OUT_DIR/logs/`. Preflight inventories and stage logs are stored under
`OUT_DIR/preflight/<run-id>/logs/`. The inventory records host and
serving-container software and selected hardware firmware versions for both
nodes when available.

Finalize and commit the benchmark code and configuration before allocating the
GPUs. The campaign refuses tracked, staged, or untracked changes under the
fingerprinted benchmark paths (`bench`, `configs`, `scripts`, `plotting`,
and the requirements files). Use a fresh output
directory for methodology `steady-exact-v4`; earlier campaigns live under
`baselines/` and are never resumed into.

With the locked virtual environment active, run the hardware-free plan first:

```bash
export PYTHONNOUSERSITE=1
export OUT_DIR=results/rdma-v4-paper-2026-11-12
PLAN_ONLY=1 scripts/run_job.sh
```

The default plan has 16 model groups and 44 model/configuration pairs. Six
concurrencies and three replicates schedule 132 server launches and 846
measurement windows. Each scheduled phase has a 750-second minimum: 120 seconds
of warmup, 600 seconds of measurement, and 30 seconds of cooldown. The total is
165 hours before automatic extensions, downloads, canaries, and model
startup. Of the windows, 594 use dual-node configurations. The minimum
accelerator use is 300 GB10-hours across the participating nodes. Start Ray on
the YAML-selected head and worker, then run this on the selected head inside
`tmux`, using the same `OUT_DIR`.
`scripts/connectx_env.sh` loads local runtime settings and defaults to RDMA with NCCL
transport logging:

```bash
scripts/run_job.sh
```

The job revalidates the clean commit and locked Python environment, records
`client_environment.json` and checks Ray membership, the runtime, and GPU
availability. Distributed campaigns run the cluster-wide all-reduce gate and
the pairwise interconnect diagnostic with idle GPUs. It then works through
`configs/models.yaml` one model at a time:

1. **acquire** the current model group's pinned snapshot on the head with
   `predownload.sh` for its selected labels, immediately before its canary or
   measurement runs;
2. **mirror** the snapshot to each worker cache for distributed runs;
3. **measure** every config it lists in 3 replicates, rotating the config
   order between replicates (see below);
4. **purge** the snapshot and vLLM compile cache from each participating host.

With `MODELS_ONDISK` unset or `0` and the default `PURGE_WEIGHTS=1`, peak
per-node cache use is the largest selected snapshot, about 163 GB for
Qwen3-Next 80B BF16. The canary purges each
group in JIT mode. `PURGE_WEIGHTS=0` retains weights after measurement. In
dual-node campaigns, single-node launches run inside the Ray head container
(`SINGLE_CONTAINER=ray`).

Before the first measurement, a **canary pass** acquires each model group on
the head using the same pinned-snapshot step for single- and dual-node runs,
mirrors it to the worker when needed, launches it once under every config with
the strict stream contract and the client tokenizer preflight, and purges it
again in JIT mode. It collects every failure and stops the job before any
measurement if one failed. The default pass launches each of the 44 model/configuration pairs
once. It is skipped automatically after success for the same commit, matrix,
image, and network policy. `STOP_AFTER_CANARY=1 scripts/run_job.sh` runs the
canary pass and exits before measurements. Run it after changing the image or
`models.yaml`.
`ALLOW_CANARY_FAILURES=1` measures the models that passed.

Set `MODELS_ONDISK=1` to run the same campaign from complete pinned Hugging
Face snapshots in `HF_CACHE`. The cache root must contain `hub/`, including
the model and tokenizer revisions listed in `configs/models.yaml`.

```bash
MODELS_ONDISK=1 HF_CACHE="/media/$USER/external-drive/huggingface" \
  scripts/run_job.sh
```

Disk mode forces `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1`. It checks
that the serving image is installed locally and validates all selected head
snapshots before the canary pass. Each model group is checked again before
use. Missing or incomplete snapshots fail locally without a Hub download.
Dual-node groups use the existing mirror to copy snapshots to the worker
over the cluster network. Set `HF_CACHE` in each node's `.env` before starting
Ray; the worker needs space for its mirrored snapshots.

Disk mode retains model snapshots and disables Hugging Face garbage pruning
during canary and measurement cleanup, including failure cleanup.
Compile-cache clearing follows the existing policy: after each canary group,
and after measurement groups when `PURGE_WEIGHTS=1`. Both modes use the same
selection, canaries, rotated replicate schedule, workloads, measurement
checks, resume checks, and finalization. Disk mode records the mode and head
cache path in campaign identity; use a separate `OUT_DIR` when switching modes
or paths. The local serving image and locked client dependencies must be
installed before an offline run. See the [offline bundle guide](offline/README.md).

A paper point is published only with zero failed requests, at least 20
successful requests, complete required power coverage, and complete unambiguous
vLLM metric series. Power and metric samplers must also pass a live preflight
before the long measurement window starts.

Every measurement call uses `--skip-done`, so rerunning the same command fills
only compatible gaps. A model whose replicates are all complete is skipped
without being downloaded again. Resume is deliberately strict: if an existing
row for the same model/config comes from a different methodology, config,
source, client environment, or serving policy, the sweep fails before another
expensive point and tells you to choose a fresh `OUT_DIR`.

Run only one campaign against this physical head/container pair at a time. The
orchestrators and cache utilities share a host resource lock, so acquisitions,
mirrors, purges, and measurements cannot overlap. A competing operation waits
for the configured lock timeout. Keep the committed source and YAML unchanged
until the campaign is complete.

`scripts/predownload.sh` is the pinned-snapshot acquisition command used by
`run_job.sh` per model group and by direct `run_models.sh` launches per model.
It uses the same pinned image, cache mount, model ids, and revisions as
serving. It sizes each pinned revision from the Hub's per-file
listing (`scripts/hf_snapshot_size.py`), net of blobs already in the cache, and
exits on an API failure before the first download. `CHECK_ONLY=1` uses Hugging
Face local-only resolution and fails on a missing or partial snapshot; it never
substitutes a newer cached revision. `MODEL_LABELS` restricts acquisition,
mirror, purge, and `run_models.sh` to the listed labels.

`run_job.sh` verifies the exact rectangle before plotting and again afterward,
when it atomically writes the final artifact manifest. To repeat that final
fail-closed check explicitly:

```bash
python scripts/validate_campaign.py verify \
  --models configs/models.yaml \
  --experiment configs/experiment.yaml \
  --out-dir "$OUT_DIR" \
  --concurrencies 1 4 8 16 32 64 \
  --repeats 3 \
  --manifest "$OUT_DIR/results/campaign_manifest.json"
```

New campaigns keep measurement artifacts in `OUT_DIR/results/`, figures and
reports in `OUT_DIR/figs/`, and diagnostic logs in `OUT_DIR/logs/`. Existing
campaigns with a root-level `index.csv` remain readable and resumable.

The verifier requires exactly the planned rows and repeat IDs, validates the
indexed artifact sizes and SHA-256 digests, provenance consistency, request and
observability quality, server logs/policies, and the dual-node all-reduce CSV.
It also seals configs, trace (when used), dependency locks, benchmark/plot
source, client environment, raw data, telemetry, summaries, logs, policies,
all-reduce data, index, and figures into `campaign_manifest.json`. Run it on
the head node: raw telemetry and server logs are not in git (see
[Raw data and the repository](#raw-data-and-the-repository)).

Campaign knobs for `run_job.sh`: `MODELS_YAML` (default
`configs/models.yaml`), `MODELS_ONDISK` (`0` or `1`), `OUT_DIR`, `CONCURRENCIES`, `REPEATS`
(default 3), `CANARY_FIRST` (`auto`, `0`, `1`), `STOP_AFTER_CANARY`,
`ALLOW_CANARY_FAILURES`, `PURGE_WEIGHTS`, and the subset selectors
`CAMPAIGN_LABELS` and `CAMPAIGN_CONFIGS`. The old `FULL_REPEATS`,
`REPEAT_CONCS`, and `REPEAT_TOTAL` knobs are rejected rather than silently
ignored.
Set `MODELS_YAML` in the environment or `.env` to use another model matrix,
such as `MODELS_YAML=configs/models-small.yaml scripts/run_job.sh`. The matrix
file is part of campaign identity. Use a fresh `OUT_DIR` when its contents
change.

Key environment variables for the multi-model wrapper: `MODELS_YAML` (default
`configs/models.yaml`), `OUT_DIR`, `BASE_URL`, `POWER_BACKEND`,
`CONCURRENCIES`, `CONFIG_YAML`, `REPEATS` (default `3`), `ONLY_REPEAT`,
`STATUS_ONLY`, `SINGLE_CONTAINER`, `CANARY_ONLY`, `MODEL_LABELS`, and
`READY_TIMEOUT` (seconds to wait for a model to load, default `1800`).
`READY_STALL_TIMEOUT` (default `900`, `0` disables) fails a launch early when
its server log gains nothing but the EngineCore's once-a-minute
`shm_broadcast` heartbeat for that long; workers that fall silent while the
engine keeps waiting are deadlocked, not slow.
`PROBE_TIMEOUT` bounds the two-token streaming canary (default `600`), and
`CACHE_PREFLIGHT=1` is the default; keep the local revision check enabled for
full runs. The wrapper also honors launcher and network variables from the
Configuration section, including `HF_TOKEN`, `HF_CACHE`, `VLLM_IMAGE`,
`VLLM_CONTAINER` and the NCCL transport
settings. The wrapper clears model-specific launch
overrides before applying each matrix entry, so an unrelated `QUANT`,
`TOKENIZER`, or `TRUST_REMOTE_CODE` value in `.env` cannot leak into the next
model.

An optional model-matrix `max_num_seqs` sets and fingerprints vLLM's server
scheduler limit across that checkpoint's configs. No checkpoint in the current
matrix sets this field. Record a future sequence limit in `configs/models.yaml`
and validate it with the canary before measurement.

### Replicates and statistics

The PMBS26 campaign measured each point once in a 1500-second window. The
variance subset repeated five points selected after inspection of their
margins. The `steady-exact-v4` methodology uses three independent launches for
every model, config, and concurrency.

- A replicate is one fresh server launch followed by an ascending concurrency
  sweep. The launch includes memory profiling, allocator state, compilation, and
  cluster setup.
- The campaign runs three replicates per model/configuration/concurrency point.
- Config order rotates between replicates: `single`, `tp2`, `pp2`; `tp2`, `pp2`,
  `single`; then `pp2`, `single`, `tp2`.
- Each measurement window lasts at least 600 seconds. The closed-loop window
  extends in 60-second steps until 20 requests have started or 3600 seconds
  have elapsed.
- Figures plot the replicate mean with its min-max band. Tables print mean ±
  the 95% Student-t half-width.
  `scripts/variance_report.py` writes per-point CV/CI and a Welch interval for
  every pairwise config margin at every concurrency to
  `OUT_DIR/figs/stats/`. A claim that one config beats another needs its Welch
  interval to exclude zero. These are per-comparison intervals, not
  family-wise corrected.

### Raw data and the repository

Raw telemetry (`*.raw.jsonl`, `*.power.jsonl`, `*.vllm_metrics.jsonl`) volume
depends on campaign duration and model output. `.gitignore` keeps raw telemetry
and plain `.log` files out of git. To preserve logs in a campaign commit,
create one sibling ZIP per ignored log:

```bash
scripts/archive_logs.py zip 'results/<campaign-dir>'
```

Each `name.log.zip` contains `name.log` and stays beside it. The source log
remains on disk and stays ignored. Add the ZIP files to the campaign commit.
Restore plain logs from ZIPs with:

```bash
scripts/archive_logs.py unzip 'results/<campaign-dir>'
```

Unzip leaves the ZIP files in place and does not overwrite an existing log.
Commit `OUT_DIR/results/index.csv`, `OUT_DIR/results/*.summary.json`, the
`OUT_DIR/results/serving_policy_*.json` files, the interconnect CSVs,
`OUT_DIR/results/client_environment.json`, `OUT_DIR/results/campaign_manifest.json`,
and `OUT_DIR/figs/`. Archive the raw data outside the repository:

```bash
scripts/pack_raw.sh results/xyz      # -> ../dgx-spark-raw/xyz-raw-<date>.tar.zst
```

The archive scans recursively, including raw telemetry and logs under
`OUT_DIR/preflight/`. It ships a `SHA256SUMS` file; extracting it back into the
result directory restores everything `validate_campaign.py verify` hashes.
Raw files that were committed before this policy (under `baselines/`) remain
tracked.

### Baselines and comparisons

`baselines/` holds the PMBS26 TCP campaign, its variance subset, and the
October RDMA pilot; `baselines/README.md` documents each one, and the git tag
`pre-rdma-campaign-2026-10-15` pins them at their original paths. Two sets of
models overlap under the same labels and revisions, and `run_job.sh` compares
both with `scripts/compare_campaigns.py`:

- the Llama 3.1 8B ladder against the PMBS26 TCP baseline
  (`figs/stats/compare_vs_pmbs26_tcp.md`): transport and software changed together;
- Qwen3-Next 80B (NVFP4 and BF16), the pilot pair kept in the matrix, against
  the pilot (`figs/stats/compare_vs_rdma_pilot.md`): same transport and
  cabling, so the difference isolates the image, window, and replicate
  changes.

The pilot's rows are not merged into the new index. They are single-repeat
`steady-exact-v3` rows, so Qwen3-Next is re-measured with three replicates. The
pilot's Nemotron Super 49B and Nemotron Puzzle 75B pairs are not in the current
matrix.

### Transport evidence and the TCP ablation

`NCCL_IB_DISABLE=0` only permits RDMA; NCCL falls back to sockets silently
when the RoCE handshake fails. With `NCCL_DEBUG=INFO` and
`NCCL_DEBUG_SUBSYS=INIT,NET` on both Ray containers (the `connectx_env.sh` defaults),
NCCL logs the transport of every channel into the server log.
`run_models.sh` fails a dual launch whose log shows the wrong transport, and
`scripts/audit_nccl_transport.py` writes a per-launch table (RDMA devices,
GPUDirect RDMA channels, verdict) to `figs/stats/nccl_transport_audit.md`.

To attribute differences to RDMA alone, rerun a pre-registered subset over TCP
with the same image and harness, into its own directory. The most
transport-sensitive cases are small dense models (all-reduce latency is a
large share of their per-token time) and the overlap with the PMBS26 baseline:

```bash
# On both nodes: restart Ray with the TCP fallback.
scripts/start_ray.sh stop
NCCL_IB_DISABLE=1 scripts/start_ray.sh head
NCCL_IB_DISABLE=1 scripts/start_ray.sh worker 192.0.2.10:6379  # on each worker
# On the selected head: same harness, TCP all-reduce thresholds, subset matrix.
NCCL_IB_DISABLE=1 ALLREDUCE_MIN_1G_BUSBW_GBPS=1.8 \
  OUT_DIR=results/tcp-ablation-2026-11-12 \
  CAMPAIGN_LABELS="llama3.1-8b llama3.1-8b-fp8 llama3.1-8b-nvfp4" \
  CAMPAIGN_CONFIGS="tp2 pp2" \
  scripts/run_job.sh
```

The subset contains 18 launches and 108 windows. Its minimum scheduled phase
time is 22.5 hours before extensions and launches. Finalization runs with
`--completed-only` for subsets.

## Workloads And Traces

The default `configs/experiment.yaml` workload spans short prompts and
long-context prompts:

```yaml
buckets:
  - {input_len: 128,  output_len: 128, weight: 1.0}
  - {input_len: 1024, output_len: 256, weight: 1.0}
  - {input_len: 4096, output_len: 256, weight: 1.0}
  - {input_len: 8192, output_len: 512, weight: 0.5}
```

With `use_token_ids: true` and a tokenizer configured, prompts are exact
token-id lists: randomized slices of a larger token buffer whose first tokens
are overwritten with a per-request counter tag, so every prompt is unique from
its first KV block and no request can hit another's cached prefix. The launcher
also disables vLLM prefix caching by default (`PREFIX_CACHING=1` re-enables):
random slices alone repeated often enough that cache hits skipped up to a third
of prefill work in some models while models whose launch had caching disabled
did all of it, which contaminated cross-model comparisons.

FlashInfer autotuning is also off by default (`FLASHINFER_AUTOTUNE=1`
restores vLLM's default) and recorded in the serving policy as
`flashinfer_autotune: "0"`. The pinned vLLM 0.29.0 averages autotune timings
over the world process group, which deadlocks pipeline-parallel startup when
the two stages tune different kernels (see Troubleshooting). One setting for
single, tp2, and pp2 keeps kernel selection comparable across configs; report
it with the results.

A JSONL trace can replace buckets by setting `trace_path` in the YAML. Each
line can contain:

```json
{"input_len": 1024, "output_len": 128}
{"input_len": 512, "max_tokens": 64, "prompt": "optional prompt text"}
```

Relative trace paths are resolved relative to the experiment YAML. The harness
hashes the trace bytes before a run and records `trace_sha256` in the resolved
configuration, summary, and index, so editing the trace invalidates resume even
when its path stays the same.

When `use_token_ids` is true, the harness preserves requested lengths by
building synthetic token-id prompts. When `use_token_ids` is false and a prompt
is present, the prompt text is sent directly. Trace lines define the request
*mix*, not a timestamped schedule. With `balanced_workload: true`, each trace
entry is used once per seeded, shuffled epoch; with it false, entries are
sampled randomly with replacement. Weighted bucket workloads use a smooth
weighted scheduler in balanced mode, so even a short contiguous request slice
closely follows the configured proportions.

## Outputs

Every measurement point writes these files under `out_dir`:

- `<run_tag>.raw.jsonl`: one JSON record per request, including TTFT, E2E,
  exact delta-token timestamps, final usage count, finish reason, stream-end
  state, inter-token gaps, success state, and error text.
- `<run_tag>.power.jsonl`: the timestamped raw head and, for dual runs, worker
  power samples used for window integration, with GPU temperature in Celsius
  and GPU/node identity when the sensor reports it. It is written whenever a
  power backend is active.
- `<run_tag>.thermal.log`: timestamped output from `sensors`, sampled once per
  second on the head and, for dual-node runs, the worker. The summary records
  its path, SHA-256, and byte count under `artifacts.thermal_samples`. Canary
  captures use the same format in the campaign `logs/` directory.
- `<run_tag>.vllm_metrics.jsonl`: timestamped raw values and label sets for the
  required vLLM Prometheus series whenever metrics scraping is active.
- `<run_tag>.summary.json`: aggregate metrics, capacity samples, server-side
  token counters, the served model and label, a `server_info` block (capacity
  and launch configuration), optional energy metrics, the full resolved
  configuration, observed workload-bucket counts, and the actual
  `warmup_extension_s`, `load_extension_s`, and `drain_s` phase timings. It also
  carries methodology/config/source/serving/experiment provenance hashes and
  the client environment, live deployment hash, pinned revisions, repeat
  number, and a versioned temperature summary for the request window.
- `index.csv`: one row per measurement point for plotting sweeps. Each row is
  tagged with `model`, `model_label`, and `repeat_id` and carries the provenance,
  server-side counters, and capacity columns below alongside the client-side
  latency/throughput metrics. The benchmark refuses to append if the existing
  header is not exactly the current schema. It records the path, byte count,
  and SHA-256 for the raw request data, summary, raw power, raw vLLM metrics,
  and serving-policy artifact. All point artifacts are fsynced and atomically
  renamed before the index row can make that point resumable.

Campaign result files are under `OUT_DIR/results/`: immutable
`serving_policy_*.json` launch records, the fingerprinted `allreduce_ray_*.csv`,
the `interconnect_extra_*.csv` send/recv benchmark, `client_environment.json`,
and the final `campaign_manifest.json`. Figures and tables are under
`OUT_DIR/figs/`, including replicate statistics, the NCCL transport audit, and
baseline comparisons under `OUT_DIR/figs/stats/`. Diagnostic logs are under
`OUT_DIR/logs/`, including server launch logs and the run log. The manifest is the
paper bundle's integrity inventory; rerun the verifier after any intentional
figure regeneration. Raw telemetry and logs stay out of git; see
[Raw data and the repository](#raw-data-and-the-repository).

When several models were run into one `index.csv` (see Benchmarking Multiple
Models), `plot_results.py` writes a cross-model `model_comparison` figure and a
`capacity_table`, then a full per-model figure set under
`OUT_DIR/figs/<model_label>/`.
Restrict to one model with `--model <label>`.

The run tag has this shape:

```text
<config_label>_<mode>_<concurrency-or-qps>_r<repeat>_<YYYYmmdd-HHMMSS>-<nanoseconds>
```

When `--model-label` is explicit, as it is in `scripts/run_models.sh`, the run
tag is prefixed with that label:

```text
<model_label>_<config_label>_<mode>_<concurrency-or-qps>_r<repeat>_<YYYYmmdd-HHMMSS>-<nanoseconds>
```

Plot all rows in an index:

```bash
python plotting/plot_results.py --index "$OUT_DIR" --format both
```

Available formats are `pdf`, `png`, and `both`. The plotting script writes
throughput scaling, latency-throughput, tail latency, goodput, capacity,
reliability, and energy figures when the needed columns are present. Series use
the colorblind-safe Okabe-Ito palette and are also distinguished by marker and
line style, so identity never rests on hue alone. Add `--serif` for a Times-like
body font matching an IEEE paper, and `--table` to also emit a paper-ready
per-point summary as `OUT_DIR/figs/summary_table.tex` (booktabs) and
`OUT_DIR/figs/summary_table.md`.

The reliability and energy figures use these definitions:

- The reliability figure is two panels. The left panel is the real reliability
  signal: the share of *finished* requests that returned an error (this is zero
  across the reference sweep). The right panel is the share of requests that both
  started and completed inside the measurement window
  (`requests_started_and_completed_in_window / requests_completed`), using the
  same population of successful requests in numerator and denominator. At high
  concurrency it falls because long successful requests outlive the
  window. Failed requests appear only in the left panel. The
  conventional completion count, `requests_completed_in_window`, also includes
  requests that began during warmup and is therefore not used as that numerator.
  This is a windowing/backlog indicator, not the server dropping requests, and
  the panels are separated so the two are never conflated.
- The energy figure marks distributed points whose power samples cover fewer
  than TP × PP nodes. Energy per token is a lower bound and tokens per watt is
  an upper bound for those points.

Before drawing anything, the script prints a short data-quality report: per
configuration it lists the number of points, the measurement window(s) used,
peak observed throughput, and any point with zero completions in the window.
Mixed measurement windows within one series are called out, since windowed
rates stay comparable but the per-point sample sizes behind the percentiles do
not.

Repeated loads in `index.csv` can come from `REPEATS>1` or a rerun. The plot
averages compatible rows into one point per load, reports the number of copies,
and shades the min-max spread across copies behind the mean line for the
headline metrics. Failed or zero-completion copies remain in the aggregation;
dropping them would create survivorship bias. The plotter rejects duplicate
repeat IDs and refuses to combine rows when methodology, config/source/client
hashes, serving policy, live deployment, server capacity, power scope, or
measurement boundaries differ anywhere across the curve. Paper plots also fail
closed when the recorded intended concurrency set or repeat-ID rectangle is
incomplete. `--allow-incomplete` converts those failures to warnings only for
diagnostic plots; do not use it for publication figures. Separately, any point
whose *least populated
copy* has fewer than `--min-samples` successful requests (default 20) is circled
and listed in a warning. Tail latency uses the stricter `--min-p99-samples`
threshold (default 100), also per-copy. This shows up at the lowest loads, where
few requests start within the window even when the server keeps up; a longer
`--measure-s` gives more samples to trust.

## Metric Semantics

Warmup, measurement, and cooldown run as one continuous load phase. In
closed-loop mode, the logical measurement window opens only after `warmup_s`
has elapsed and every worker has completed its first request. The configured
cooldown is also a minimum: replacement load continues until all requests that
started in the measurement window finish, then the remaining replacements
drain. The summary reports `configured_warmup_s`, actual `warmup_s`,
`warmup_extension_s`, `load_extension_s`, and `drain_s`. The window's
`perf_counter` bounds (`window_start_perf`, `window_end_perf`) and a wall-clock
anchor (`window_start_unix`) are stored in
the summary so `raw.jsonl` token timestamps can be re-aggregated post hoc.

The client records two accounting sets for each logical window:

- Throughput counts tokens *received during the window* across all requests,
  including requests started in warmup and requests still streaming when the
  window closes. It should track `server_gen_tps` closely at every load.
- Latency percentiles, goodput, and `requests_completed` cover requests
  *started in* the window and tracked to completion, even when they finish
  after it closes. Completed-in-window counts survive as
  `requests_completed_in_window` and `tok_thru_completed_tps` for the
  methodology diagnostic figure only. The stricter
  `requests_started_and_completed_in_window` is the intersection used for the
  reliability window-containment ratio.

Per-request metrics:

- `TTFT`: `t_first_token - t_start`, where the first token is the first
  returned delta token ID.
- `ITL`: gaps between adjacent returned token IDs. If one SSE event contains
  several IDs, they receive the same arrival timestamp and therefore have zero
  within-burst gaps. The summary `itl_s` block reports percentiles over all
  gaps from successful requests started in the measurement window.
- `mean_itl`: average ITL for one request. The summary `mean_itl_s` block
  reports percentiles over per-request means.
- `E2E`: `t_end - t_start`, including stream completion.

The vLLM-specific streaming contract is checked strictly: a successful record
must contain exact delta token IDs, a clean `[DONE]`, final usage matching the
ID count, the requested output length, and `finish_reason: length`. A truncated
or otherwise ambiguous stream remains in the raw data as a failed request
rather than silently becoming a shorter successful sample.

Aggregate metrics:

- `request_throughput_rps`: successful requests started in the window (tracked
  to completion) divided by `measure_s`.
- `output_token_throughput_tps`: tokens received during the window (all
  requests) divided by `measure_s`. Index column `tok_thru_tps`; this exact
  client token-ID rate is the headline throughput in every plot and table.
- `goodput_rps`: started-in-window successes per second whose TTFT is at or
  below `ttft_slo_s` and whose per-request mean ITL is at or below `itl_slo_s`.
- `goodput_itl2_rps`: the same, but against the looser `itl_slo_s2` ITL tier.
- Capacity: sampled from vLLM Prometheus metrics. The index uses
  `kv_cache_usage_*`, `requests_running_*`, and `requests_waiting_*` columns.
  The scraper accepts both `vllm:kv_cache_usage_perc` and the older
  `vllm:gpu_cache_usage_perc` metric name.
- Energy: power samples from the measurement window produce `mean_power_w`,
  `energy_per_token_j`, and `tokens_per_watt`. The head samples locally and
  Ray pins one sampler to each worker. `mean_power_w_worker` sums worker power
  and `mean_power_w` sums the head and workers. `power_nodes` records
  coverage. The GPU power scope for `nvidia_smi` is `gpu_devices`. Power is
  linearly interpolated at both window boundaries and trapezoidally integrated;
  `mean_power_w` is that window energy divided by its duration.

Server-side counters (from vLLM `/metrics`, differenced over the logical window):

- `server_prompt_tokens`, `server_generation_tokens`,
  `server_prompt_tokens_cached`: prefill, decode, and prefix-cache-hit token
  counts the server actually processed during the window.
- `server_gen_tps`: the Prometheus generation-counter delta divided by the
  scraper's actual first-to-last sample span. It is a diagnostic, not the
  headline rate: scrape samples do not land exactly on the logical boundaries.
  The `server_vs_client_throughput` figure plots it against the exact client
  token-ID rate; a material gap is a diagnostic for stream/accounting or
  scrape-boundary differences.
- `num_preemptions`: requests vLLM preempted during the window, a capacity
  pressure signal.

Served-model capacity and launch configuration (constant per server, captured
once from `/v1/models`, vLLM `cache_config_info`, the optional server log, and
optionally the Hugging Face model config):

- `max_model_len`, `kv_cache_dtype`, `gpu_memory_utilization`, `block_size`,
  `gpu_blocks`: the launch-time KV cache configuration.
- `total_kv_tokens`: group-aware vLLM `kv_cache_size_tokens`, or the startup
  log's `GPU KV cache size` when supplied. `gpu_blocks * block_size` is used
  only for ordinary attention caches. Hybrid attention/Mamba models have
  physical blocks shared across cache groups, so that multiplication is not a
  valid token capacity; `hybrid_cache` and `total_kv_tokens_source` make the
  distinction explicit.
- `worker_weight_gb`, `worker_kv_cache_gb`, `max_concurrency`: exact per-worker
  vLLM startup-log facts when `--server-log` is provided. The multi-model
  orchestrator captures and passes this log automatically.
- `weight_gb`, `kv_cache_gb`: optional full-checkpoint/full-KV estimates from
  Hugging Face metadata when `collect_hf_metadata: true` or
  `--collect-hf-metadata` is used. These fields describe the checkpoint and
  full-KV estimate. For quantized or repartitioned serving runs, the log-derived
  worker fields describe the launched workers.

The index-backed capacity numbers are collected into `capacity_table.tex`/`.md`
by `plot_results.py --table`.

## Choosing The Measurement Window

Closed-loop measurement starts after the configured warmup and after every
worker completes its first request. The logical window extends in configured
steps until `min_window_requests` is reached or `max_measure_s` is reached.
Output-token throughput counts tokens received during the window across all
requests. Latency percentiles use requests started in the window and tracked to
completion. After the window, replacement load continues until measurement
requests finish and the configured cooldown elapses. The
[`server_vs_client_throughput` figure](#metric-semantics) compares client and
server token rates; the completed-only series reports the earlier accounting.

Guidance:

- Treat `warmup_s` as the minimum stabilization time. In closed-loop mode the
  harness automatically waits longer if any worker's initial request is still
  running, so the shipped `120` seconds cannot open the window in the middle of
  a slow first wave: at high concurrency on the slowest models the first-wave
  rule stretches warmup to the worst request lifetime automatically.
- Treat `measure_s` as the minimum window and let `min_window_requests` size
  the slow points. The shipped `600` seconds with a 20-request floor backs
  p50/p90 in every replicate: a slow c=1 point extends in 60 s steps (up to
  `3600` s) instead of reporting a median from a handful of requests. p99 at
  the slowest low-load points stays below the 100-sample target per replicate;
  the plots flag those points as low-n instead of reporting them as reliable.
  Inspect the plotter's per-copy sample warnings after the run.
- Treat `cooldown_s` as a minimum (shipped `30`). If a measurement-started
  request remains active, the harness keeps replacement load running until it
  finishes, preventing drain-down bias without guessing the worst lifetime, so
  a long minimum cooldown only adds wall time.
- Keep `request_timeout_s` above the worst queue-plus-stream lifetime. The
  shipped `14400` seconds gives measurement-started requests room to finish
  under severe backlog instead of converting slow successes into client
  timeouts.
- Aim for at least 20 started-in-window requests for medians and at least 100
  for p99; these are the plotting defaults. Prefer many more at loads you will
  quote.
- Keep the configured window consistent across a sweep and across configs you
  compare. Points extended by the minimum-sample rule share the configured
  window and are listed in the plotter's data-quality report.
- Replicate every point on separate launches (`REPEATS=3`, the campaign
  default) rather than lengthening one window: see
  [Replicates and statistics](#replicates-and-statistics).

## Power Telemetry

The lightweight smoke config sets `power_backend: none`; the full
`configs/experiment.yaml` enables `nvidia_smi`. The script wrappers defer to
whichever YAML they run (they only pass `--power-backend` when the
`POWER_BACKEND` environment variable is set), so sweeps sample power by default
with `configs/experiment.yaml`. Override per run with `POWER_BACKEND` for
sweeps or `--power-backend` for a single point:

```bash
POWER_BACKEND=nvidia_smi scripts/run_models.sh single
# Smoke/diagnostic config: power is deliberately optional.
CONFIG_YAML=configs/smoke.yaml POWER_BACKEND=none CONCURRENCIES=1 REPEATS=1 \
  scripts/run_all.sh single
python -m bench.run_benchmark --power-backend sysfs --config configs/smoke.yaml
```

Changing the backend does not weaken the full config's coverage requirement.
To make power optional for a non-paper experiment, use a separate YAML with
`require_power_data: false`; merely setting `POWER_BACKEND=none` against the
full config correctly fails validation.

Backends:

- `nvidia_smi`: reads GPU power from `nvidia-smi`.
- `sysfs`: reads a hardware monitor file named by `power_sysfs_path`; values are
  interpreted as microwatts.
- `tegrastats`: parses named rails from `power_rails`, or all matched rails if
  the list is empty.

Validate the backend on DGX Spark before using energy numbers. `nvidia_smi`
reports the GPU device/board telemetry domain, not whole-GB10-module,
whole-node, system, or wall power. The index records this as
`power_scope=gpu_devices`, and plots label it as GPU energy.

For distributed runs, `scripts/run_all.sh` discovers and samples every Ray GPU
worker. One launch uses TP × PP nodes. With `require_power_data: true`, a
point requires positive power and dense samples from every serving node.
The full workload also sets
`require_vllm_metrics_data: true`, so missing request-running/waiting, KV-usage,
prompt/generation-token, or preemption samples; a scrape gap over five seconds;
an incomplete counter span; or a non-advancing generation counter while the
client receives tokens rejects the point. Disable these requirements only for an explicitly
non-paper diagnostic run.

Temperature fields use telemetry schema version 2. Summary values include the
window-only mean, maximum, valid sample count, maximum observed sample gap,
sensor source, units, and head/worker coverage. Missing readings remain null
with an explicit status. GPU temperature is diagnostic and does not gate a
result. The thermal log contains timestamped host `sensors` output, including
available NIC ASIC sensors. A missing `sensors` command is recorded in that
log and does not gate a result.

## Troubleshooting

- `ModuleNotFoundError` for `pandas`, `aiohttp`, or `yaml`: activate the Python
  3.12+ virtual environment, reinstall `requirements.lock`, and rerun
  `python scripts/check_environment.py` with `PYTHONNOUSERSITE=1`.
- `Connection refused` or model resolution fails: confirm vLLM is running and
  `curl http://127.0.0.1:8000/v1/models` works from the benchmark client.
- A direct `launch_server.sh` dual-node launch reports a missing revision: run
  `scripts/predownload.sh <config>` while Hub access is available, then mirror
  the checked snapshot to the worker. `run_models.sh` performs these steps for
  its selected model automatically.
- `/v1/models` works but the readiness probe fails: inspect the server log and
  try the same two-token streaming completion manually. The benchmark requires
  vLLM's delta `token_ids`, final usage, `finish_reason: length`, and `[DONE]`;
  a proxy or server that strips those fields is not compatible with exact-token
  accounting.
- Smoke test works but real runs are slow or fail: the real config uses much
  longer prompts and outputs. Reduce buckets temporarily or increase
  `request_timeout_s`.
- vLLM returns `400 Bad Request` with a maximum context length message: make
  sure `MAXLEN`/`--max-model-len` is at least the largest `input_len +
  output_len` in the workload. The default experiment needs `8704`.
- `goodput=0.00` with successful requests: the run completed, but the measured
  TTFT or mean ITL did not meet `ttft_slo_s`/`itl_slo_s`. Check `goodput_itl2_rps`
  (the looser `itl_slo_s2` tier) for a less strict service target, or loosen the
  SLOs. On bandwidth-bound hardware, dense models can floor above a strict ITL
  even unloaded, so a strict `goodput_rps` of 0 across the sweep is expected, not
  a bug.
- `PyTorch was not found` from Transformers on the benchmark client is expected
  and harmless: `requirements.txt` intentionally does not install PyTorch
  because the harness only loads tokenizers and model configs locally. vLLM and
  PyTorch run inside the serving container.
- `index schema mismatch` on a run or `Expected N fields` in plotting: the index
  columns changed between versions and a new run tried to append to an old
  `index.csv`. Write to a fresh `OUT_DIR` (or move the old index aside) and plot
  the old and new indexes separately.
- `required provenance is incomplete` under `configs/experiment.yaml`: use
  `run_models.sh` so the exact 40-hex revisions and genuine 64-hex launch-policy
  fingerprint are forwarded together. A manual server needs the same evidence;
  do not use an all-zero, random, or otherwise fabricated hash. For plumbing
  diagnostics that make no paper claim, use `configs/smoke.yaml`.
- `required power coverage is incomplete` or required vLLM metrics are missing:
  the full config deliberately did not write a paper row. Check `nvidia-smi`,
  `/metrics`, both Ray nodes, and the worker-power actor, then rerun the point.
  Use a separate diagnostic YAML with the corresponding `require_*` field false
  only when incomplete observability is intentional.
- An on-the-fly FP8 launch fails while serializing an AOTAutograd graph cache
  (`PicklingError`): confirm `TORCHINDUCTOR_AUTOGRAD_CACHE=0` reaches the vLLM
  and Ray containers. This disables the problematic disk cache, not graph
  compilation, and is the uniform default for all configs.
- `run_models.sh` skips a model with a timeout or "launcher exited": that model
  failed to come up (often OOM). Check the newest matching
  `OUT_DIR/logs/server_<label>_<config>_*.log` (logs are never overwritten);
  set a lower `GPU_UTIL` for the campaign, add a `quant`, or move it to the
  dual-node configs if it does not fit on one GB10. The
  orchestrator continues to the next model rather than aborting the whole
  sweep.
- `weight_gb`/`kv_cache_gb` blank in the index: the model config or Hub metadata
  could not be fetched, including when a gated repository lacks `HF_TOKEN`.
  HTTP-derived launch fields such as `gpu_blocks` and `block_size` still
  populate. For a hybrid attention/Mamba cache, `total_kv_tokens` is left blank
  unless vLLM exposes a group-aware token capacity or `server_log` supplies its
  startup value; reporting `gpu_blocks * block_size` there would be wrong.
- Tokenizer download fails: set `HF_TOKEN`, log in with the Hugging Face CLI, or
  set `tokenizer` to a local tokenizer path.
- HF cache access fails: check the reported path, effective UID:GID, directory
  owner, and mode. Set `HF_CACHE` in each node's `.env` to a user-owned path
  with enough space. The probe does not change directory ownership.
- Docker cannot access the GPU: verify `docker run --gpus all ... nvidia-smi`
  works with your container runtime.
- Dual-node launch says Ray is not active: run `scripts/start_ray.sh head` on
  the head and `scripts/start_ray.sh worker <head-address>:6379` on each worker, then check
  `docker exec vllm-spark ray status`.
- `tp2`/`pp2` launch dies with `HFValidationError: Repo id must be in the form
  ...` quoting a `/hf-cache/hub/...` path, raised by a
  `RayWorkerWrapper` at the worker's IP: the model's weights are not in the
  worker node's HF cache (each node has its own; acquisition runs on the head).
  `run_models.sh` mirrors automatically; a direct `launch_server.sh` requires
  `scripts/mirror_worker_cache.sh tp2|pp2|all` from the head before relaunch.
- `pp2` launch stops logging during `[AutoTuner]: Tuning ...` and the server
  log then shows only `No available shared memory broadcast block found in 60
  seconds` once a minute until the readiness timeout: the two pipeline stages
  deadlocked in FlashInfer autotuning. This failure was observed during the
  October 2026 canary on the Nemotron 3 Super NVFP4 checkpoint, which is no
  longer in the current matrix. vLLM 0.29.0 synchronizes per-tactic
  timings, the cache broadcast, and a barrier over the world group. When the
  stages tune different kernels, one stage waits on a collective the other
  never joins. The
  signature is one stage logging `Autotuning process ends` while the other
  stops mid-tuning, and neither logging `Graph capturing finished` afterward.
  Upstream fixed this in vllm-project/vllm#57197 (first released in v0.32.0;
  the cache-hit variant in #57635). Keep `FLASHINFER_AUTOTUNE=0` (the default)
  on the pinned 26.09 image. The vLLM `[shutdown]` and `SIGTERM received`
  lines at the end of such a log are run_models.sh stopping the server, not
  a host shutdown.
- `tp2`/`pp2` launch passes the cache preflight but hangs during model load
  with no engine output: NCCL cannot finish the RDMA handshake. Run
  `ibdev2netdev` on both nodes and confirm one UP device per port. Run
  `scripts/verify_connectx.sh` and check routing between the Ray node addresses.
  Restart Ray with `NCCL_DEBUG=INFO` and read the `NET/IB : Using ...` line
  in the launcher output to see which devices NCCL selected. Set
  `NCCL_IB_HCA` to the full device list when some are missing.
- A campaign run over the TCP fallback (`NCCL_IB_DISABLE=1`) fails the
  allreduce gate: the default floor of 16 GB/s at 1 GiB is calibrated for
  RDMA. Set `ALLREDUCE_MIN_1G_BUSBW_GBPS=1.8` for the fallback campaign.
- `PREFLIGHT FAILED` for local memory, or `low free memory` before a tp2/pp2
  launch: both preflights already drop clean file pages from the Hugging Face
  cache without applying anonymous-memory pressure. A remaining
  shortage may be unrelated clean cache, another
  process on that node (check `ps aux --sort=-rss`), or a `gpu_util` too high
  for its baseline usage (`util x MemTotal` must fit in `MemFree`).
- `tp2`/`pp2` launch fails with `ray.exceptions.OutOfMemoryError: Task was
  killed due to the node running low on memory` naming one node's IP: Ray's
  node memory monitor killed a worker. Inspect `MemFree`, `MemAvailable`, and
  process memory on that node. Release memory from your own processes or ask
  the sysadmin to inspect host memory use before restarting Ray.
- Same `ray.exceptions.OutOfMemoryError`, but it happens later, right after
  `Available KV cache memory: ...` logs during model load rather than at Ray
  startup: the model exceeds available unified memory. The campaign defaults to
  `0.80`; set a lower `GPU_UTIL` for the campaign or lower `gpu_util_default`
  in `configs/models.yaml` for a persistent change.
- Dual-node performance looks like management-network traffic: run
  `scripts/verify_connectx.sh` on each host, check the routes between the Ray node addresses,
  and watch interface byte counters during a distributed run.
- No energy figure is generated: rerun with a non-`none` power backend. The
  plotting script skips energy when the index has no power columns.
- `plot_results.py` reports `Expected N fields` (and the schema versions match):
  an older `index.csv` row was likely missing a trailing newline before another
  run appended, concatenating two rows. New runs guard against this; split the
  concatenated row or start a fresh `OUT_DIR`.
- The canary pass stops the job: every failure is listed at the end of the
  pass. Fix the entry or image (a model card's minimum vLLM version is the
  usual cause), commit, and rerun; the marker `OUT_DIR/.canary_passed` makes
  later runs skip a pass that already succeeded. `ALLOW_CANARY_FAILURES=1`
  measures the models that passed.
- `NCCL used NET/Socket ... although NCCL_IB_DISABLE=0`: the RoCE handshake
  failed and NCCL fell back to TCP, so the launch was refused rather than
  measured as RDMA. Check `ibdev2netdev` on both nodes and the
  `NET/IB : Using` line in the server log, then restart Ray. A warning about
  missing NCCL channel lines means Ray was started without `NCCL_DEBUG=INFO`
  (restart Ray on each host with `NCCL_DEBUG=INFO`).
- `purge` refuses with `serving processes still running`: a vLLM server or
  Ray serving worker is still alive on that node. Stop it
  (`docker exec vllm-spark pkill -f 'vllm serve'`) and rerun
  `MODEL_LABELS=... scripts/purge_model_cache.sh`.
- `predownload` reports too little space: it reserves the exact remaining
  bytes of the pinned snapshot plus a 10 GiB free-space buffer by default.
  Set `PREDOWNLOAD_MIN_FREE_GB` to adjust the buffer or point `HF_CACHE` at a
  larger drive.
- The cache has shared blobs left from earlier runs: start Ray on both nodes,
  review `DRY_RUN=1 scripts/purge_model_cache.sh`, then run
  `scripts/purge_model_cache.sh` to remove detached revisions, incomplete
  downloads, and unreferenced shared blobs. Pruning is enabled by default. Set
  `PURGE_CACHE_GARBAGE=0` to skip pruning while deleting selected snapshots.

## Development Checks

Useful checks after editing the repository:

```bash
export PYTHONNOUSERSITE=1
python scripts/check_environment.py
PLAN_ONLY=1 scripts/run_job.sh
python -m compileall bench plotting scripts
python -m unittest discover -s tests -v
(for script in scripts/*.sh; do bash -n "$script" || exit 1; done)
python -m pip check
python scripts/models_for_config.py configs/models.yaml single
python plotting/plot_results.py --index results/index.csv --out /tmp/dgx-spark-figs --format png --table
```

The repository does not require `shellcheck` or `ruff`. Install either tool to
run its additional lint checks.

## Paper Mapping Checklist

- Single Spark: run the `single` closed-loop concurrency sweep.
- Dual Spark: run `tp2` and `pp2` sweeps with the same model, tokenizer,
  workload, SLO, and measurement window.
- Uncertainty: every number comes from 3 independent launches. Quote means
  with the 95% intervals from `figs/stats/replicate_stats.md`, and claim an
  ordering between configs only where its Welch interval excludes zero.
- RDMA evidence: cite the all-reduce and send/recv microbenchmarks
  (`allreduce_ray_*.csv`, `interconnect_extra_*.csv`) and the per-launch
  transport audit (`figs/stats/nccl_transport_audit.md`: transport, RDMA
  devices, GPUDirect RDMA channels for every dual-node launch).
- RDMA vs TCP: report the transport ablation with the same image and harness
  (see [Transport evidence and the TCP ablation](#transport-evidence-and-the-tcp-ablation)).
  The PMBS26 comparison also changed software.
- Precision ladders: state the KV-cache dtype per checkpoint (index column
  `kv_cache_dtype`). ModelOpt FP8/NVFP4 checkpoints serve an FP8 KV cache;
  BF16 and Qwen's FP8 checkpoints keep BF16, so a ladder step changes both.
- Multiple models: list them in `configs/models.yaml` and drive them with
  `scripts/run_models.sh <config>` (see Benchmarking Multiple Models). Report the
  cross-model `model_comparison` figure and `capacity_table` from
  `plot_results.py --table`.
- Capacity: use `kv_cache_usage_*` and `requests_waiting_*` columns plus the
  per-run `vllm_metrics` summaries. Use exact client `tok_thru_tps` as the
  throughput result and `server_gen_tps` as the counter/scrape diagnostic. The
  `weight_gb`, `kv_cache_gb`, `total_kv_tokens`, `gpu_blocks`, `block_size`,
  `kv_cache_dtype`, `gpu_memory_utilization`, and `max_model_len` columns give
  the served-model capacity and launch configuration for the platform/model
  table.
- Energy: enable a validated power backend and report the summary `energy`
  block for the same window as throughput. For `nvidia_smi`, describe it as GPU
  energy (`power_scope=gpu_devices`), not system or wall energy.
- Interconnect model validation: record the fingerprinted
  `allreduce_ray_*.csv` from `scripts/ray_allreduce_bench.sh` alongside the
  serving sweep.
- `tp2`/`pp2` capacity interpretation: cross-node collectives and pipeline
  activation transfers add communication. The reference campaign measured
  higher dual-node ITL at matched load. A short measurement window can record
  zero completions while requests remain in flight. Inspect the window length,
  sample count, KV occupancy, and request completions before interpreting a
  throughput change. Record the fingerprinted Ray/NCCL all-reduce CSV with the
  sweep.
