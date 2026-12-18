# Using `cluster.py` to manage the DGX Spark cluster

Run `./cluster.py` from the development checkout. On the management head, run `cluster.py` after [installing the controller](#transfer-and-install-the-controller) and adding `~/.local/bin` to `PATH`. You can also use `~/.local/bin/cluster.py` directly.

## Command tree

```text
cluster.py [--config FILE] [--profile NAME] COMMAND ...
├── Workstation commands
│   ├── build
│   │   ├── controller --output DIR
│   │   ├── bundle [--emulated] [--include-models] [--output DIR | OUTPUT_DIR]
│   │   ├── config [--output DIR]
│   │   └── patch [--base REFERENCE] [--output DIR] [--include-client-deps]
│   ├── compare [--output RECEIPT_FILE] [--head-config FILE]
│   ├── push artifact SOURCE [--to HEAD_DIR | --disk LOCAL_DIR] [--check]
│   └── pull
│       ├── results HEAD_SOURCE [LOCAL_DEST] [--check]
│       └── sync [--dest LOCAL_ROOT] [--check]
└── Management head commands
    ├── stage artifact SOURCE [--check]
    ├── deploy ARTIFACT [--check] [--nodes NODE ...]
    ├── install BUNDLE_DIR [--check] [--nodes NODE ...]
    ├── patch PATCH_DIR [--check] [--nodes NODE ...]
    ├── register BASE_BUNDLE [--check] [--nodes NODE ...]
    ├── configure [--check] [--nodes NODE ...]
    ├── start [--check] [--nodes NODE ...]
    ├── restart [--check] [--nodes NODE ...]
    ├── stop [--check] [--nodes NODE ...]
    └── status [--nodes NODE ...]
```

`Workstation commands` and `Management head commands` indicate where to run each command. Type the command and any subcommand as shown. Replace uppercase placeholders with your paths, profile, or node IDs. Brackets mark optional arguments, `|` marks mutually exclusive choices, and `...` after `NODE` allows additional node IDs. Run `./cluster.py --help` for the command list, or add `--help` after a command such as `./cluster.py build patch --help` for its arguments and defaults.

## Compose a command

1. Select the command for the operation. `build` creates an artifact, `push artifact` transfers it from the workstation, `stage artifact` imports it from a head-visible path, and `deploy` applies a published artifact on the management head. Independent commands such as `configure` and `start` operate on the installed harness.
2. Choose the inventory before the command. Pass `--config FILE` to use a file other than `~/.config/dgx-cluster/cluster.toml`. `build config` captures this inventory. `build patch` queries the head using this inventory unless `--base` is supplied. Transfers use the inventory's `controller` settings.
3. Choose node targets for management operations. Put `--profile NAME` before the command to select a profile other than the inventory's `default_profile`. Add `--nodes NODE ...` after the command and its required arguments to limit it to specific IDs in that profile. Omitting `--nodes` selects the entire profile. The inventory's management head runs the command. The selected profile defines the Ray head.
4. Supply paths for the machine that owns them. `push artifact` accepts the local default name `bundle`, `source-patch`, or `config-patch`, or an explicit workstation path. It publishes to the artifact type's fixed directory in `controller.shared_root`. Controller packages retain their directory name. Use `--disk LOCAL_DIR` for mounted media or `--to HEAD_DIR` for a different directory on the management head. `stage artifact` takes a head-visible path and publishes it in `controller.shared_root`. `deploy` takes a directory name under that root or a path that resolves inside it. Standalone `install`, `patch`, and `register` take the shared artifact's path.
5. Add `--check` to preview an operation that supports it. The command's help describes the preview. Exit `0` indicates success, `1` indicates a failed or incomplete operation, and `2` indicates invalid arguments or inventory. For commands run on the same machine, use Bash `&&` to run each command only if the preceding one succeeds.

On an x86 workstation, build the ARM64 bundle in the default local directory and transfer it to the management head.

```bash
./cluster.py build bundle --emulated &&
  ./cluster.py push artifact bundle
```

On the management head, set `ARTIFACT_NAME` to the directory name reported by `push artifact` or `stage artifact`. Set `INVENTORY`, `PROFILE`, and `NODE` to the target values from your site. Keep these values fixed when composing a sequence for the same node.

```bash
cluster.py --config "$INVENTORY" --profile "$PROFILE" deploy "$ARTIFACT_NAME" --check --nodes "$NODE"
```

## Prerequisites

- The connected x86 development machine needs Python 3.12, Docker Buildx with ARM64 build support, OpenSSH, rsync, `tar`, and `sha256sum`. The existing bundle builder uses `zstd` when available and otherwise uses gzip. See the [offline build prerequisites](../offline/README.md#build).
- Site provisioning supplies working internal networking, user accounts, SSH access, Python, Docker permissions, drivers, and writable node-local storage. The head needs ARM64 CPython 3.12 with `venv` support, rsync for transfers, and home directory space for the controller and Ansible environment. The workstation connects to the management head. The controller reaches workers over Ansible SSH. The head and workers have no internet access.
- Configure the management head's SSH alias on the workstation and the workers' aliases on the management head. Verify host keys through the site's existing procedure.

## Configure the inventory

Copy the [sample inventory](../cluster_management/cluster.example.toml) to `~/.config/dgx-cluster/cluster.toml` on the workstation and management head. Use the same node IDs, paths, and profiles in both copies.

| Inventory section | What to set |
| --- | --- |
| `[controller]` | Set `node` to the management head's node ID and `ssh_target` to its workstation SSH alias. Set `shared_root` to the artifact directory that selected nodes can read at the same resolved path. Set `results_root` to the directory the management head reads for result transfers. |
| `[nodes.<id>]` | Set each node's `hostname` and Ray IPv4 address (`ray_ip`). For each node other than the management head, set its `ssh_target` as seen from the management head. Override `source_dir`, `python`, or `container` here when a node differs from `[defaults]`. |
| `[profiles.<name>]` | Set `nodes` to a list of unique node IDs and `head` to the Ray head's ID in that list. Set `default_profile` at the top of the file. Use disjoint sets of nodes for profiles that run concurrently. |
| `[defaults]` | Use `install_batch = 1` when nodes share the campaign resource lock. |

## Build the offline controller on x86

From the repository root on the development machine, choose a fresh artifact directory.

```bash
artifacts="$HOME/cluster-artifacts"
mkdir -p "$artifacts"

./cluster.py build controller --output "$artifacts/controller-001"
```

`build controller` copies the management source, playbooks, sample inventory, and installer into the release directory. The wheelhouse build runs Python 3.12 on the builder's native architecture and downloads hash-locked ARM64 wheels for `ansible-core` and its dependencies. It validates ARM64 dependency resolution with networking disabled. The ARM64 management head verifies installation, dependency consistency, and the Ansible version before activating the controller. Use the same command with a fresh output directory for each controller release.

## Transfer and install the controller

Choose a mounted disk or rsync to the management head. For rsync, set the head's SSH destination in the workstation inventory.

```bash
# Mounted disk on the workstation.
./cluster.py push artifact "$artifacts/controller-001" \
  --disk /media/dan/cluster-transfer
```

```bash
# Workstation-to-head rsync, when available.
./cluster.py push artifact "$artifacts/controller-001" \
  --to '~/cluster-inbox'
```

For a disk transfer, attach the disk to the management head. Open a terminal on the management head and set `package` to the path delivered by the transfer. Use the actual mount path for external media.

```bash
# On the management head after an rsync transfer.
package="$HOME/cluster-inbox/controller-001"
# For external media, set package to its mounted controller-001 directory.
bash "$package/install-controller.sh"
```

The installer checks `SHA256SUMS`, copies the release to a fresh directory under `~/.local/share/dgx-cluster/releases/`, and installs Ansible from the bundled wheels into a virtual environment there. It updates the `~/.local/bin/cluster.py` symlink after verifying Ansible. The same steps install controller updates. Inventory and logs live outside the release. The benchmark harness and its Python environment have their own installation procedure below.

For the first install, copy the edited inventory to `~/.config/dgx-cluster/cluster.toml` on the head. Check the management head and one worker using the sample node IDs.

```bash
"$HOME/.local/bin/cluster.py" status --nodes gx10-00 gx10-01
```

## Deployment tiers

The default shared artifact root is `/opt/shared/llm-benchmarking`. Older inventories specifying `/opt/shared` or `/opt/shared/dgx-cluster` resolve to this root. Create it with permissions for the management account and mount it at the same path on all nodes. Each harness installation defaults to `~/dgx-spark-llm-serving-benchmark` on its node.

| Tier | Local build command | Directory name | Contents |
| --- | --- | --- | --- |
| 1 | `cluster.py build config` | `config-patch` | `configs/` and the selected TOML inventory |
| 2 | `cluster.py build patch` | `source-patch` | Harness source snapshot and configs, selected inventory, optional client wheelhouse |
| 3 | `cluster.py build bundle` | `bundle` | Harness source, configs, selected inventory, Docker image, client wheelhouse, optional model cache |

The local build root is `offline/cluster-deploys/` relative to the development checkout. Each build writes to its corresponding directory and replaces the previous artifact after the new build passes checksum verification. Replacement requires staging space for the new artifact alongside the previous one. Use `--output PATH` on any of the three builds to configure both the location and directory name. The bundle command also accepts a positional output directory. A failed build retains the previous artifact.

`push artifact` and `stage artifact` verify checksums and replace the corresponding shared directory when its contents differ. Publication and deployment share a lock on the management head. The installed harness and campaign results reside outside these directories. Source snapshots and full bundles include the selected TOML inventory if it exists. When it differs from the active head inventory, deploy the entire previous profile so the controller can switch topology. Retain a copy of any artifact needed for rollback before replacing its local or shared directory.

### Tier 1. Configs and topology

Edit the model or workload YAML under `configs/` and the inventory TOML on the workstation. Select the inventory containing the desired node list, Ray head, addresses, and settings. The checked-in four-node and three-node inventories are `cluster_management/cluster.toml` and `cluster_management/cluster.three-node.toml`.

```bash
inventory=cluster_management/cluster.three-node.toml
./cluster.py --config "$inventory" build config &&
  ./cluster.py --config "$inventory" push artifact config-patch
```

On the management head, retain its current inventory until deployment. Apply the patch to the entire profile. The controller checks the proposed inventory and host settings, stops the previous profile, applies the config snapshot to the proposed nodes, writes `.env.cluster` on each node, publishes the new head inventory, and starts the proposed Ray membership.

```bash
cluster.py deploy config-patch --check
cluster.py deploy config-patch
cluster.py status
```

The config patch reconciles managed files under `configs/`, including deletions, and preserves other managed source files and installed Docker and Python runtimes. It requires a compatible registered harness on each proposed node. For additional nodes that have no harness, provision them using the retained `bundle` and any compatible source snapshot. The management head stops reachable members of the previous profile. An unreachable removed worker can be omitted if the previous Ray head confirms it is absent from live membership. The previous Ray head must be reachable. To move management to another host, stop the old cluster, install the controller and current inventory on the new management head, and stage the config patch there.

### Tier 2. Build and deploy a source snapshot

`build patch` queries the selected profile's Ray head over SSH, relaying through the management head when they differ. The receipt at `~/dgx-spark-llm-serving-benchmark/.offline-release.json` records managed source paths, SHA-256 hashes and modes, Docker image identity, Ray version, Python ABI, client lock, wheelhouse hashes, and the applied artifact identity. A current checkout and the receipt suffice to build a source-only snapshot. Existing nodes must have the recorded compatible runtime.

```bash
# On the workstation.
./cluster.py compare
./cluster.py build patch &&
  ./cluster.py push artifact source-patch
```

```bash
# On the management head.
cluster.py deploy source-patch --check
cluster.py deploy source-patch
```

`compare` displays changes against the selected Ray head's registered file inventory, observed managed-file drift, management inventory hash, and changes to runtime build inputs. Use `--head-config FILE` when the head uses an inventory outside `~/.config/dgx-cluster/cluster.toml`.

To build on a workstation without SSH access to the head, copy the installed receipt to the workstation or export it when connected. `--base` also accepts a verified retained bundle or source snapshot.

```bash
./cluster.py compare --output offline/cluster-deploys/deployed.json
./cluster.py build patch --base offline/cluster-deploys/deployed.json
```

Add `--include-client-deps` to ship a replacement host-client wheelhouse after a client lock change. Deploy it using `cluster.py deploy source-patch`. Build a full bundle for changes to the image build inputs, Ray pin, or target Python ABI. The separately installed Ansible controller must support these artifact formats. Install the current controller release before using the three tiers for the first time.

For an older installation with a legacy receipt or no receipt, stage its matching original bundle and run `cluster.py register /opt/shared/llm-benchmarking/bundle --check` followed by the same command without `--check` if verification succeeds. Registration verifies installed source and runtime. A node that fails verification requires a compatible installation before patching.

### Tier 3. Build, deliver, and deploy a full harness

Build on the x86 workstation. Add `--include-models` when the existing offline model-cache option is required.

```bash
./cluster.py build bundle --emulated &&
  ./cluster.py push artifact bundle
```

For external media, push with `./cluster.py push artifact bundle --disk /actual/mount`, connect the disk to the management head, then run `cluster.py stage artifact /actual/mount/bundle`. Deploy from shared storage on the head. Stop benchmark and serving workloads on the selected nodes before deploying. Add `--check` to preview the deployment.

```bash
cluster.py deploy bundle
```

The installer prepares the node-local client environment and Docker image on every selected target. Run campaigns with the existing scripts on the selected Ray head. If the Ray head differs from the management head, invoke the campaign script in its installed checkout over noninteractive SSH from the management head. [Offline installation guide](../offline/README.md#transfer-and-install) · [Campaign runbook](campaign-runbook.md)

## Deploy gates and recovery

`deploy` selects `install` for a verified full bundle and `patch` for a verified source snapshot, config patch, or legacy delta. A worker-only deployment requires a running Ray head and a release compatible with the running peers. Include the attached workers when deploying the Ray head. Use one full-profile deployment for a runtime change that would make running peers incompatible.

`deploy --check` verifies the artifact on the management head and previews which selected Ray containers would stop. A config patch also validates the proposed inventory, host settings, registered runtimes, and source before stopping the previous profile. Per-node release preflight runs again after the stop gate. Configure, runtime compatibility, and membership checks use the installed release during their apply gates.

| Gate | Performs | Standalone command for recovery |
| --- | --- | --- |
| Prepare | Resolve the shared path, verify checksums, identify the artifact type, and load the controller | `deploy ARTIFACT --check` after verifying the path or staging the artifact |
| Stop | Check ownership, workload activity, and attached workers. Stop selected workers before the selected head | `stop` |
| Release preflight | Verify the shared artifact and release requirements on all selected nodes | `install BUNDLE_DIR --check`, `patch PATCH_DIR --check`, or retry `deploy config-patch` |
| Release apply | Install the bundle or apply the patch to the selected nodes | `install BUNDLE_DIR`, `patch PATCH_DIR`, or retry `deploy config-patch` |
| Configure | Apply inventory settings to `.env.cluster` where they differ | `configure` |
| Start | Start the head before workers when selected and verify the resulting Ray membership | `start` |

The controller holds its mutation lock across the apply gates. On failure it exits before later gates. Completed changes remain in place, and a failed gate can leave a subset of nodes changed. Fix the reported condition, use the printed retry command with the same inventory, profile, and node selection, then run the remaining commands in gate order. For example, after a successful retry of `patch`, run `configure` and `start` with that selection. Use `status` to inspect the installed release and running Ray members.

The operation ID identifies a directory under `~/.local/state/dgx-cluster/`. Read `output.log` for console output, `operation.json` for gate outcomes and retry commands, and `node-<id>.log` for node diagnostics. The release backend checks existing receipts and recovers interrupted node-local transactions on retry. For config deployments, retry `deploy config-patch` with the same artifact after correcting a failed gate. Target-inventory diagnostics use the `target-` prefix.

## Set or change worker settings from the head

Put shared settings in `[defaults.env]` and per-node overrides in `[nodes.<id>.env]` in the [management head inventory](#configure-the-inventory). These tables accept string values for `HF_CACHE`, `CX_IFACE`, `NCCL_SOCKET_IFNAME`, `GLOO_SOCKET_IFNAME`, `NCCL_IB_DISABLE`, `NCCL_IB_HCA`, `NCCL_IB_GID_INDEX`, and `NCCL_NET_PLUGIN`.

`configure` writes `.env.cluster` beside each selected node's `.env`. The harness loads `.env` first, then `.env.cluster`, then applies caller-exported values. If an older harness cannot load `.env.cluster`, apply a compatible snapshot or install a newer bundle before running `configure`.

To change settings on a running cluster, preview the changes from the management head. Stop the affected Ray containers once workloads are idle, apply the settings, and start them again. This example changes one worker while the head is running.

```bash
cluster.py configure --check --nodes gx10-02 &&
  cluster.py stop --nodes gx10-02 &&
  cluster.py configure --nodes gx10-02 &&
  cluster.py start --nodes gx10-02
```

Add provisioned workers and remove workers through the config deployment described above. For an uninstalled worker, use `install` and `patch` from the proposed inventory before starting it. Check membership with `status`.


## Retrieve results

```bash
# On the workstation. Copy a finished experiment to ./benchmark-001.
./cluster.py pull results benchmark-001

# Copy it to this exact, unused destination.
./cluster.py pull results benchmark-001 /media/dan/archive/benchmark-001

# Preview missing experiment directories, then sync them into local results/.
./cluster.py pull sync --check
./cluster.py pull sync
```

`pull sync` skips every remote directory whose name already exists in the local results root. Existing result files and directories retain their contents. Use `--dest LOCAL_ROOT` to sync into another root or an explicit result pull to a fresh name. A failed or changing transfer publishes no final destination. Read the summary for failed and skipped paths.

For a campaign running on a different Ray head, set the inventory's `controller.results_root` to a shared directory and set the existing campaign's `OUT_DIR` to an absolute path inside it. For example, with `/opt/shared/llm-benchmarking/results` as the shared results root, use `OUT_DIR=/opt/shared/llm-benchmarking/results/benchmark-001`. Workstation sync can then read the run through the management head.

## Inspect or restart selected nodes

```bash
# Inspect one node without changing containers.
cluster.py status --nodes gx10-02

# Restart one worker independently, with the compatible head running.
cluster.py restart --nodes gx10-02

# Switch to the other example Ray head after stopping overlapping deployments.
cluster.py --profile pair start --check
cluster.py --profile pair start
```

After a failed install or patch, use `status` and the per-node logs to identify completed and incomplete nodes. Fix the reported condition and rerun the same command with the same artifact and selection. Interrupted transactions recover on the affected nodes. The controller verifies previous successes before skipping them.

To redeploy a prior release, stop the affected workloads and Ray containers from the management head. Run `cluster.py install` with the known-good bundle, apply the dependency and source updates for the desired release, and check the host settings with `configure --check` before starting Ray.

Management logs are under `~/.local/state/dgx-cluster/` on the machine that ran the command. Keep the operation ID when reporting an unreachable node, release mismatch, or incomplete rollout.
