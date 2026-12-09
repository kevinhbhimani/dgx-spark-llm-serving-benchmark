# DGX Spark cluster management operator runbook

The controller commands and artifact formats are defined in the [implementation specification](cluster-management-spec.md). The [implementation plan](cluster-management-plan.md#verification-and-rollout-gates) defines the site rollout gates.

Build and transfer artifacts from the workstation. After site provisioning, install, configure, patch, and check the selected Sparks from the management head. Each command targets the entire profile unless you pass `--nodes`.

## Prerequisites

- The connected x86 development machine needs Python 3.12, Docker Buildx with ARM64 build support, OpenSSH, rsync, `tar`, and `sha256sum`. The existing bundle builder uses `zstd` when available and otherwise uses gzip. See the [offline build prerequisites](../offline/README.md#build).
- Site provisioning supplies working internal networking, user accounts, SSH access, Python, Docker permissions, drivers, and writable node-local storage. The head needs ARM64 CPython 3.12 with `venv` support, rsync for transfers, and home directory space for the controller and Ansible environment. The workstation connects to the management head. The controller reaches workers over Ansible SSH. The head and workers have no internet access.
- Add workstation-side OpenSSH configuration for the management head alias and head-side OpenSSH configuration for the worker aliases. Verify the host keys through the site's existing procedure. Edit the [sample inventory](../cluster_management/cluster.example.toml) for the SSH aliases, results root, and writable shared root. Use the same logical inventory on the workstation and head. Verify that selected workers can read the same shared path. Set `install_batch = 1` when nodes share the campaign resource lock.

## Build the offline controller on x86

From the repository root on the development machine, choose a fresh artifact directory. Save the edited inventory as `~/.config/dgx-cluster/cluster.toml`. The controller release includes `cluster_management/cluster.example.toml`.

```bash
artifacts="$HOME/cluster-artifacts"
mkdir -p "$artifacts"

python3 cluster.py build controller --output "$artifacts/controller-001"
```

`build controller` copies the management source, playbooks, sample inventory, and installer into the release directory. It includes a hash-locked wheelhouse for `ansible-core` and its dependencies built with ARM64 Python 3.12. The build verifies that the wheelhouse installs with networking disabled. Use the same command with a fresh output directory for each controller release.

## Transfer and install the controller

Use the external disk or rsync to the management head. The workstation inventory must contain the SSH alias before using rsync through the CLI.

```bash
# Mounted disk on the workstation.
python3 cluster.py push artifact "$artifacts/controller-001" \
  --disk /media/dan/cluster-transfer

# Workstation-to-head rsync, when available.
python3 cluster.py push artifact "$artifacts/controller-001" \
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

Use the absolute launcher path if `~/.local/bin` is outside your `PATH`. Subsequent head examples use `cluster.py` from that directory.

## Build, deliver, and install a full harness

Build on the x86 workstation. Add `--include-models` when the existing offline model-cache option is required.

```bash
python3 cluster.py build bundle --emulated "$artifacts/bundle-001"
python3 cluster.py push artifact "$artifacts/bundle-001"
```

The default push destination is the shared root in the inventory. For external media, push with `--disk`, connect the disk to the management head, then run `cluster.py stage artifact /actual/mount/bundle-001`. Staging imports the bundle into shared storage when workers lack direct access to the disk. The following examples use the sample shared root.

```bash
# On the management head. Stop the previous cluster if it is running and idle.
cluster.py stop
cluster.py install /opt/shared/dgx-cluster/bundle-001 --check
cluster.py install /opt/shared/dgx-cluster/bundle-001
cluster.py configure --check
cluster.py configure
cluster.py start
cluster.py status
```

The installer prepares the node-local client environment and Docker image on every selected target. Run campaigns with the existing scripts on the selected Ray head. If the Ray head differs from the management head, invoke the campaign script in its installed checkout over noninteractive SSH from the management head. [Offline installation guide](../offline/README.md#transfer-and-install) · [Campaign runbook](campaign-runbook.md)

## Set or change worker settings from the head

Put common settings in `[defaults.env]` in the head's inventory. Use `[nodes.<id>.env]` for values that differ on one Spark, such as its cache path or interface name. Set each node's Ray address in its inventory entry. `configure` writes the selected hosts' settings to `.env.cluster` beside their existing `.env` files. For an older harness that cannot load `.env.cluster`, apply a compatible snapshot or install a newer bundle from the head before running `configure`. [Inventory settings](cluster-management-spec.md#host-settings-from-the-management-head)

To change settings on a running cluster, preview the changes from the management head. Stop the affected Ray containers once workloads are idle, apply the settings, and start them again. This example changes one worker while the head is running.

```bash
cluster.py configure --nodes gx10-02 --check
cluster.py stop --nodes gx10-02
cluster.py configure --nodes gx10-02
cluster.py start --nodes gx10-02
cluster.py status --nodes gx10-02
```

To add a preprovisioned worker, add it to the inventory and profile. Run `install` with the compatible bundle, apply any required patches, run `configure`, and run `start` from the management head. Use `--nodes` with the new worker's ID for each command. Check membership with `status`.

## Apply a source snapshot

Build the snapshot against a retained bundle or earlier snapshot that identifies the intended Docker and client runtime. A compatible node may have a different registered source release. Add `--include-client-deps` to ship a replacement host-client wheelhouse while keeping the image and Ray runtime compatible.

```bash
# On the workstation.
python3 cluster.py build patch --base "$artifacts/bundle-001" \
  --output "$artifacts/harness-002"
python3 cluster.py push artifact "$artifacts/harness-002"

# On the management head.
cluster.py stop
cluster.py patch /opt/shared/dgx-cluster/harness-002 --check
cluster.py patch /opt/shared/dgx-cluster/harness-002
cluster.py start
```

For a dependency update, build and deliver the replacement wheelhouse with the source snapshot. Apply `deps-002` from the management head using the same stop, patch, and start steps.

```bash
# On the workstation, with the updated client lock in the checkout.
python3 cluster.py build patch --base "$artifacts/bundle-001" \
  --include-client-deps --output "$artifacts/deps-002"
python3 cluster.py push artifact "$artifacts/deps-002"
```

Use the retained `deps-002` artifact as the reference for the next source-only patch. Keep the same client lock in the development checkout.

```bash
# On the workstation, after deps-002 has been applied on the selected nodes.
python3 cluster.py build patch --base "$artifacts/deps-002" \
  --output "$artifacts/harness-003"
python3 cluster.py push artifact "$artifacts/harness-003"
```

Apply `harness-003` from the management head using the same stop, patch, and start steps. If a node still has the old client dependencies, apply the dependency update from the head before retrying the source-only patch.

For an older installation with a legacy receipt or no receipt, run `cluster.py register /opt/shared/dgx-cluster/bundle-001 --check` from the head, followed by the same command without `--check` if verification succeeds. Supply the bundle matching its installed runtime. A legacy receipt lets registration verify the installed source after a prior source-only update. If the command cannot verify the installed source or runtime, perform a full install before patching.

## Retrieve results

```bash
# On the workstation. Copy a finished experiment to ./benchmark-001.
python3 cluster.py pull results benchmark-001

# Copy it to this exact, unused destination.
python3 cluster.py pull results benchmark-001 /media/dan/archive/benchmark-001

# Preview missing experiment directories, then sync them into local results/.
python3 cluster.py pull sync --check
python3 cluster.py pull sync
```

`pull sync` skips every remote directory whose name already exists in the local results root. Existing result files and directories retain their contents. Use `--dest LOCAL_ROOT` to sync into another root or an explicit result pull to a fresh name. A failed or changing transfer publishes no final destination. Read the summary for failed and skipped paths.

For a campaign running on a different Ray head, set the inventory's `controller.results_root` to a shared directory and set the existing campaign's `OUT_DIR` to an absolute path inside it. For example, with `/opt/shared/dgx-cluster/results` as the shared results root, use `OUT_DIR=/opt/shared/dgx-cluster/results/benchmark-001`. Workstation sync can then read the run through the management head.

## Select nodes and recover a partial operation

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
