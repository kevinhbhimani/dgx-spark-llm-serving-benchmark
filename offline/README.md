# Offline DGX Spark bundle

This directory builds a bundle for DGX Spark nodes without outbound network
access. The bundle contains the pinned vLLM image with the Ray runtime, the
client wheelhouse for the target platform, and the repository source. Model
weights are excluded unless `--include-models` is set.

## Bundle contents

| File | Contents |
| --- | --- |
| `vllm-ray-image.tar.zst` or `vllm-ray-image.tar.gz` | Derived vLLM image with Ray installed |
| `wheels/` | Binary wheels for `requirements.lock` and the target platform |
| `dgx-spark-benchmark-src.tar.gz` | Repository source without Git history, generated results directories, or local secrets |
| `model-cache.tar` | Optional Hugging Face `hub/` cache |
| `install_offline.sh` | Installer for each target node |
| `BUNDLE_INFO` | Image, Ray, platform, Python, and requirements metadata |
| `SHA256SUMS` | Checksums for bundle files except `SHA256SUMS` itself |
| `SOURCE_RELEASE.json` | Source commit, file hashes, modes, symlink targets, and dependency artifact identities |
| `source_release.py` | Source update builder, validator, installer, and rollback command |
| `commit.md` | Build source commit, branch, timestamp, and working-tree status |

The builder places `install_offline.sh` at the bundle root so it can be run
after transfer.

The derived image installs the Ray version pinned in
`scripts/ray-runtime-constraints.txt` and sets `PIP_NO_INDEX=1`. The
`scripts/start_ray.sh` pip command can use the installed packages and fails if a
package is missing because the image has no package-index access.

## Build

Run the builder on a machine with network access, Docker Buildx, Python 3 with
pip, `tar`, and `sha256sum`. It pulls the base image and downloads the locked
client wheels. `zstd` is optional; the builder uses gzip when zstd is absent.

Native ARM builds require no architecture flag. From the repository root:

```bash
offline/build_bundle.sh [--include-models] [OUTPUT_DIR]
```

The default output directory is `offline/offline-bundle/`. The builder refuses
to overwrite an existing output path. The target defaults to `linux/arm64`
and Python 3.12. Set `TARGET_PLATFORM=linux/amd64` for an x86_64 target.

The builder snapshots the working tree before pulling the serving image and
records the Git commit and working-tree state. Results, secrets, virtual
environments, and bundle outputs are excluded. Image build inputs and the
client lock are read from the snapshot. Git-free source trees record an unknown
source commit.

For an x86_64 Docker host targeting DGX Spark, pass `--emulated`:

```bash
offline/build_bundle.sh --emulated [--include-models] [OUTPUT_DIR]
```

`--emulated` requires an x86_64 Docker host and `TARGET_PLATFORM=linux/arm64`.
It also requires a Docker client with `docker image inspect --platform` and
daemon API 1.49 or later. Emulated builds explicitly inspect the base image's
ID and architecture for the target platform. Unqualified inspection can return
empty metadata when only the foreign platform is stored. See
[Docker image inspection](https://docs.docker.com/reference/cli/docker/image/inspect/)
and the [containerd inspection fix](https://github.com/moby/moby/pull/54040).
The Docker daemon's architecture determines the build mode, including when a
Docker context points to another machine. An architecture mismatch without
`--emulated` stops before the base image is pulled.

Both modes create or reuse a `docker-container` builder named
`dgx-spark-offline-<endpoint-hash>`. The builder retains its cache across builds
and leaves the selected Buildx builder unchanged. The
[Docker archive exporter](https://docs.docker.com/build/exporters/oci-docker/)
requires a compatible builder driver.

The script checks the builder's advertised target platforms before pulling
vLLM. When `--emulated` is set and the builder omits ARM64 from that list,
the script checks for `buildkit-qemu-aarch64` inside the builder container.
BuildKit can use its [bundled QEMU emulator](https://docs.docker.com/build/building/multi-platform/)
for ARM64 build steps without a host-wide `binfmt` handler. If neither check
passes, the script exits before pulling vLLM. Emulated installation can take
longer than native installation, especially when a dependency builds from source.

The Dockerfile imports Ray during the image build. Import failure stops both
build modes. Buildx streams the derived image directly into the compressed
bundle archive. The builder checks the platform and records the config digest
and OCI manifest digest in `BUNDLE_INFO` without loading the derived image into
Docker. Legacy archives have a config digest only. The base image pull and the
Buildx cache still use storage on the Docker host.

### Include model weights

Model weights are excluded by default. To prepare a complete cache on a
networked cluster node, set `HF_CACHE` and download the pinned snapshots:

```bash
HF_CACHE=/media/external-drive/huggingface scripts/predownload.sh all
HF_CACHE=/media/external-drive/huggingface CHECK_ONLY=1 scripts/predownload.sh all
```

The second command checks the snapshots against `configs/models.yaml`. Then
include that cache in the bundle:

```bash
MODEL_CACHE_DIR=/media/external-drive/huggingface \
  offline/build_bundle.sh --include-models /media/external-drive/offline-bundle
```

The cache root must contain a non-empty `hub/` directory. The builder excludes
`hub/token` and `hub/.locks`; it does not validate snapshot completeness.
On an x86_64 builder, add `--emulated` to the bundle command. This option does
not change `scripts/predownload.sh`, which uses the local model matrix and the
serving image. An existing complete model cache can be archived on either
architecture.
To move the cache separately, omit `--include-models` and copy the cache to
each target node.

The builder supports `VLLM_IMAGE`, `RAY_VERSION`, `TARGET_PLATFORM`,
`TARGET_PYTHON`, `DERIVED_IMAGE`, `ZSTD_LEVEL`, and `MODEL_CACHE_DIR`
environment overrides. `RAY_VERSION` must match the version in
`scripts/ray-runtime-constraints.txt`.

## Transfer and install

Copy the complete bundle directory to each target node:

```bash
BUNDLE_DIR=/absolute/path/to/offline-bundle
rsync -avP --partial "$BUNDLE_DIR/" /media/external-drive/offline-bundle/
```

Each target node requires Docker, Python 3.12, `tar`, `sha256sum`, and the
compression tool named by the image archive (`zstd` or `gzip`). Run the copy of
`install_offline.sh` beside `SHA256SUMS` in the transferred bundle.

```bash
/media/external-drive/offline-bundle/install_offline.sh
```

The installer checks checksums, host architecture, and Python major and minor
version. It loads the image and checks its local Docker ID against the config
and manifest digests when both are available. It extracts the source to
`$HOME/dgx-spark-llm-serving-benchmark`, creates `.venv`, installs the
wheelhouse without an index, and runs `scripts/check_environment.py`. Set
`SRC_DIR` to choose another source directory. When installing model weights,
the installer extracts them to `$HOME/.cache/huggingface` unless `HF_CACHE` is
set. The installer records the extracted cache's absolute path in the node's
installed defaults.

The installer saves this machine's verified local image ID and Ray version in
`SRC_DIR/.offline-runtime.env`. Benchmark entrypoints load that file automatically
through `scripts/load_env.sh`. Manual image exports and sourcing
`scripts/connectx_env.sh` are unnecessary. Each node uses its own local image ID;
classic Docker and containerd stores can expose different IDs for the same image
contents. Keep `.offline-runtime.env` on the node where it was generated.
The cluster checks matching image contents when the local IDs differ.
Exported variables take precedence over `.env` or `ENV_FILE` settings, which take
precedence over installed defaults. Remove stale image overrides to use the
installed image. The installer preserves the existing `.env` file.

The installer sources `scripts/activate.sh` after saving the installed defaults.
That script activates `.venv`, exports its Python interpreter as `PYTHON`,
sets `PYTHONNOUSERSITE=1`, and loads the installed defaults, `.env`, and shared
network/container settings. In each new terminal, source this one file:

```bash
source "$HOME/dgx-spark-llm-serving-benchmark/scripts/activate.sh"
```

Use the installed source path when `SRC_DIR` differs from the default. The
installer activates its own process. An executed installer cannot change the
invoking terminal's environment.

New bundles register `.offline-release.json` in the installed source directory.
The receipt records the source commit, source identity, runtime artifact
identities, and installation time. Registration also caches the packaged source
under `.offline-release-source/` for subsequent patch validation.
`.offline-client-environment.json` records the validated client environment.
Verification lists local differences from the recorded release.

The source archive omits `.env` files and Git history. Configure the local
`HF_CACHE` and any per-host fabric settings after installation. Workers join
by the Ray head address. See [cluster setup](../docs/cluster-setup.md) and
[RDMA readiness](../docs/rdma-readiness.md).

## Source-only updates

Source updates reuse the original image, wheelhouse, virtual environment, and
model cache. The patch archive contains added and changed files. The target
manifest records deletions by omitting the removed paths. Changes to
`requirements.txt`, `requirements.lock`, `offline/Dockerfile.ray`, `scripts/runtime_defaults.sh`, or
`scripts/ray-runtime-constraints.txt` require a runtime rebuild.

On the build host, create a patch against the matching bundle. The builder
reads the current files on disk. Committed, staged, and unstaged changes are
eligible. The output directory must be new.

```bash
python3 offline/source_release.py build-patch
```

`build-patch` writes to the Git-ignored `offline/source-patch/` directory by
default. Pass an output path to use another directory. `--base` defaults to
`offline/offline-bundle/`. Pass a different bundle path or the previous patch
directory if the nodes already applied that patch. Pass `--include FILE [FILE ...]`
to limit the patch to exact source paths, including additions and deletions.
A scoped patch combines the selected working files with the baseline and
identifies that release by its source hash. `PATCH_INFO.json` records the
baseline and target identities.

Copy the update directory to each node. Stop campaigns and serving processes
before applying updates. Patching an active campaign changes its source
fingerprint and prevents a compatible resume. Run the included applier on each
node. It checks the copied files before applying the update.

```bash
bash /media/external-drive/source-patch/apply.sh
```

The default installation directory is `$HOME/dgx-spark-llm-serving-benchmark`.
For a different location, pass it as the first argument to `apply.sh` or set
`SRC_DIR`.

For a node without a release receipt, register it against the bundle that
matches its installed release. Register it against the same bundle if patch
validation reports unavailable pristine files. Run registration before updating
that bundle in place.

```bash
PATCH_DIR=/media/external-drive/source-patch
SRC_DIR="$HOME/dgx-spark-llm-serving-benchmark"
python3 "$PATCH_DIR/source_release.py" register \
  --bundle /media/external-drive/offline-bundle --source "$SRC_DIR"
```

To preview a patch or recheck an installation separately, use these commands:

```bash
python3 "$PATCH_DIR/source_release.py" check --source "$SRC_DIR"
python3 "$PATCH_DIR/source_release.py" verify --source "$SRC_DIR"
```

`check` validates the release receipt, archive contents, dependency inputs,
file modes, symlinks, and the staged source's client environment. It lists local
differences and the update's added, changed, and deleted paths without changing
the installation. Updates replace paths changed by the release and retain other
local files, edits, moves, and deletions. A changed release path can replace a
local file or directory.
`.env*`, results, caches, virtual environments, Git metadata, and `.offline-*`
installation state remain excluded from source snapshots. Model availability
and serving behavior remain subject to the benchmark preflights. A changed model
matrix may require separately transferring its pinned snapshots.
Archive traversal and symlinks that escape the source tree are rejected.

`apply` validates before changing files, saves the actual local source tree and
receipt under `.offline-releases/`, and records the new receipt after
verification. Backups include extra files, local edits, and the absence of moved
or deleted files. A failed application restores that snapshot. Replacement is
atomic per file; stop benchmark processes before applying. A process interruption leaves a
transaction record that blocks further updates until rollback succeeds.

```bash
python3 "$PATCH_DIR/source_release.py" rollback --source "$SRC_DIR"
```

`rollback` restores the previous snapshot's release changes and receipt or
recovers an interrupted update. Other local files remain in place. Snapshot
restoration does not run the client environment check. Restored local files can
differ from the recorded release.
Retained source history contains no wheels, container images, or model weights.
Recovery refuses to overwrite source edits that match neither recorded release.

### Update the bundle for future installations

Apply the patch to the bundle directory once any older installations that need
it have registered. Stop any installations using that bundle before applying.

```bash
python3 "$PATCH_DIR/source_release.py" apply --bundle /media/external-drive/offline-bundle
```

This refreshes the source archive, commit metadata, and checksums in place.
Future installations use that source release. Apply the same patch again if a
bundle update is interrupted.

## Run Ray and all-reduce

On every node, use its installed source directory. Scripts load that node's
verified image ID and Ray version from `.offline-runtime.env`:

```bash
cd "$HOME/dgx-spark-llm-serving-benchmark"
```

`VLLM_IMAGE` holds the full local Docker ID used to launch Ray. Docker's classic
image store can report the config digest. The containerd image store can report
the OCI manifest digest for the same image. Ray startup records a digest of
the installed image's platform, ordered filesystem layers, and runtime config.
The benchmark accepts different local IDs when those digests match. Runtime
records retain each node's launch ID. The head's scripts use its own installed
defaults when running the benchmark.

For a mixed-store cluster, restart Ray on each node after updating the source
to record the image digest. If the benchmark reports different image contents,
set `BUNDLE_DIR` to the local bundle directory, verify it with
`(cd "$BUNDLE_DIR" && sha256sum -c SHA256SUMS)`,
and load the archive in the Docker context used to run Ray. The `derived_image`
tag is reused across builds.

If Ray is already running, compare the container's image ID and launch reference
on every node. A tag change takes effect the next time the container is created.

```bash
docker container inspect --format '{{.Image}} {{.Config.Image}}' "${VLLM_CONTAINER:-vllm-spark}"
```

Start one head, then join each worker. Replace the example address with the
head's reachable IPv4 address.

```bash
# Head
RAY_NODE_IP=192.0.2.10 scripts/start_ray.sh head

# Each worker
scripts/start_ray.sh worker 192.0.2.10:6379
```

For the four-node `gx10-00` through `gx10-03` cluster, follow the
[Ethernet control and RoCE data configuration](../docs/cluster-setup.md#four-node-ethernet-control-and-roce-data).
Its Ray head endpoint is `10.65.0.129:6379`; workers advertise Ethernet addresses
`10.65.0.130`, `.131`, and `.132`. NCCL payloads use the QSFP RoCE interfaces.
The captured worker routes do not reach the head's `10.15.2.2` VLAN address.

Use separate head addresses and disjoint hosts for independent offline
clusters. After the GPUs appear in `docker exec vllm-spark ray status`,
run the cluster-wide all-reduce on the head when two or more GPUs participate.

```bash
scripts/ray_allreduce_bench.sh
```

The all-reduce output is written to
`results/allreduce_ray_<fingerprint>_<timestamp>.csv`.

## Run model benchmarks from the local cache

With the image, client dependencies, and pinned model snapshots installed
locally, the full offline campaign can run from a Git-free bundle:

```bash
SKIP_GIT_CHECK=1 MODELS_ONDISK=1 HF_CACHE="/media/$USER/external-drive/huggingface" \
  scripts/run_job.sh
```

Disk mode validates the pinned head snapshots locally, mirrors distributed
model groups to every Ray GPU worker, and retains model snapshots throughout
canaries and measurements. Set the cache path on each node before starting
Ray. `MODELS_ONDISK=0` or an unset variable selects JIT acquisition. The
campaign schedule and measurement methodology are shared by both modes.

`SKIP_GIT_CHECK` accepts `0` or `1` and defaults to `0`. Set it in `.env` or
export it before running `run_preflight_then_benchmark.sh`, `preflight.sh`,
`run_job.sh`, `run_models.sh`, `run_all.sh`, or the Python benchmark CLI. Child
processes inherit the setting. Direct Python commands require an exported
variable because they do not load `.env` themselves.

```bash
export SKIP_GIT_CHECK=1
MODELS_ONDISK=1 scripts/run_preflight_then_benchmark.sh
```

The exception bypasses repository commit and cleanliness requirements. Source,
configuration, environment, artifact, and result checks remain active.
Git-free campaigns use the source fingerprint for resume and canary identity.
Final verification records `git_checks_skipped=true`; missing Git revisions
remain blank. Source changes during the campaign fail its final source check.

Model-serving runs require complete pinned snapshots in the Hugging Face cache.
When the bundle includes `model-cache.tar`, the installer extracts it into
`HF_CACHE`. Otherwise copy a complete `hub/` cache to each node. For a custom
cache location, set the same `HF_CACHE` in each node's `.env`.

Load the installed client environment and node settings in each terminal:

```bash
cd "$HOME/dgx-spark-llm-serving-benchmark"
source scripts/activate.sh
```

On each node, validate that its cache contains every pinned snapshot required
by the run. This command is local-only and does not contact Hugging Face:

```bash
CHECK_ONLY=1 scripts/predownload.sh all
```

`launch_server.sh` defaults to `HF_HUB_OFFLINE=1`. Direct
`run_models.sh single` defaults to online mode and acquires snapshots before
launch. Set `RUN_JOB_CACHE_READY=1` to skip that acquisition step and
`HF_HUB_OFFLINE=1` to keep serving local-only. Run a single-node sweep on the
head:

```bash
RUN_JOB_CACHE_READY=1 HF_HUB_OFFLINE=1 \
  OUT_DIR=results/offline-single scripts/run_models.sh single
```

For distributed runs, validate the cache on every participating node.
`RUN_JOB_CACHE_READY=1` skips cache mirroring, so each node needs the complete
snapshot before launch. Start Ray, then run the sweep on its head.

```bash
RUN_JOB_CACHE_READY=1 HF_HUB_OFFLINE=1 \
  OUT_DIR=results/offline-tp2 scripts/run_models.sh tp2
```

Use `pp2` for two-stage pipeline parallelism. For larger clusters, add labels
such as `pp3`, `tp4`, or `tp2pp2` to the relevant `configs/models.yaml` entries
or a file selected with `MODELS_YAML`. A distributed run requires exactly
TP × PP GPU nodes. Set `CAMPAIGN_CONFIGS` to select those labels in the offline
campaign. Select `single` for a head-only Ray campaign. The cache preflight
requires the pinned files on each serving node. The
`run_job.sh` campaign wrapper requires a clean committed Git checkout unless
`SKIP_GIT_CHECK=1` is set.

## Offline troubleshooting

- `weight_gb` or `kv_cache_gb` is blank because model configuration or Hub
  metadata is unavailable: confirm that the required snapshot is in the local
  cache and that gated repositories have valid credentials on the networked
  build host.
- `client tokenizer preflight failed`: confirm the pinned tokenizer snapshot is
  complete and that the model entry's `trust_remote_code` setting is correct.
  Run `CHECK_ONLY=1 scripts/predownload.sh <config>` to validate the local
  snapshots for one serving configuration.
