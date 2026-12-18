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
| `SOURCE_RELEASE.json` | Recorded source commit, file hashes, modes, symlink targets, and dependency artifact identities |
| `source_release.py` | Source update builder, validator, installer, and rollback command |
| `commit.md` | Build checkout commit, working-tree state, and bundle timestamp |

The builder places `install_offline.sh` at the bundle root so it can be run
after transfer.

The derived image contains the Ray version pinned in
`scripts/ray-runtime-constraints.txt`. Ray startup uses the installed image
without installing packages.

## Build

For cluster-managed deployments, see the
[cluster management runbook](../docs/cluster-management-runbook.md).
`cluster.py build bundle`, `cluster.py build patch`, and `cluster.py build config`
publish their artifacts to `offline/cluster-deploys/` and replace existing
artifacts after successful verification.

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

Model weights are excluded by default. Prepare the pinned snapshots using the
separate online staging workflow, then copy its complete `hub/` cache. Run
`HF_CACHE=/media/external-drive/huggingface scripts/predownload.sh all` to
validate the copied cache against the default model matrix. Include the
cache in the bundle with the following command.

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
The receipt records the source commit, source hash, runtime artifact identities,
and installation time. Registration also caches the packaged source under
`.offline-release-source/` for subsequent patch validation.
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
`PATCH_INFO.json` records the baseline and target source hashes and any known
commits. For full updates, `target_commit` records the build checkout's `HEAD`.
A scoped patch combines the selected working files with the baseline. Its
target commit is `unknown`, and `commit.md` records the build checkout commit
separately when available. The patch builder computes the delta from the
baseline and target file inventories.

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

Use `commit.md` to review Git provenance on a node. To compare nodes, compare
the source hashes printed by `verify` and review any local file differences it
reports. Installation and update validation use packaged release metadata and
file checksums without requiring Git on the nodes.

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

This refreshes the source archive, release metadata, and checksums in place.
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

Install the serving image and locked client dependencies from the bundle.
Copy the complete `hub/` cache or install the bundled model cache. Set
`HF_CACHE` to the directory containing `hub/` on each node before starting Ray.
Distributed preflight and campaign runs read the head container's `/hf-cache`
bind mount. An explicit `HF_CACHE` on a run must match that mount.

```bash
source scripts/activate.sh
HF_CACHE=/media/external-drive/huggingface scripts/predownload.sh all
scripts/run_preflight_then_benchmark.sh
```

The master preflight also requires the pinned single-node smoke snapshot.
Distributed runs mirror selected snapshots from the head to every Ray GPU
worker and retain them. New campaigns use the source fingerprint for resume,
canary identity, and artifact verification.

Run one placement on the head with the selected Ray cluster active.

```bash
OUT_DIR=results/offline-tp2 scripts/run_models.sh tp2
```

The four-node matrix is `configs/nodes4-test/models.yaml` with
`CAMPAIGN_CONFIGS='tp4 pp4'`. The Ray GPU node count must equal TP × PP.
The [cluster setup guide](../docs/cluster-setup.md#choose-tensor-and-pipeline-parallelism)
describes custom placements.

## Offline troubleshooting

- `weight_gb` or `kv_cache_gb` is blank when the model configuration or weight metadata is unavailable.
  Confirm that the exact snapshot is in the local cache.
- `client tokenizer preflight failed`: confirm the pinned tokenizer snapshot is
  complete and that the model entry's `trust_remote_code` setting is correct.
  Run `scripts/predownload.sh <config>` to validate the local
  snapshots for one serving configuration.
