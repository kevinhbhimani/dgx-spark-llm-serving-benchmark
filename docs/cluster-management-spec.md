# DGX Spark cluster management implementation specification

This specification defines the planned `cluster.py` interface. See the [implementation plan](cluster-management-plan.md) for delivery and acceptance criteria and the [operator runbook](cluster-management-runbook.md) for build, transfer, and recovery commands.

## Execution model

| Location | Responsibilities |
| --- | --- |
| Connected x86 development machine | Build the ARM64 offline bundle, source updates, and controller releases. Transfer artifacts to the management head or a mounted disk. Pull results from the management head. |
| Offline ARM64 management head | Run `cluster.py` and a user-local `ansible-core` installation. Import disk transfers into shared storage. Execute its own Ansible tasks locally and reach workers over internal SSH. |
| Offline ARM64 workers | Read published artifacts from shared storage. Receive configuration and run the node-local installer, source update, diagnostics, and Ray lifecycle tasks through Ansible SSH. Retain node-local Docker images, client environments, configuration, and caches. |

The management head is the workstation's SSH entry point. A profile selects its Ray head independently. The management head can control a profile that excludes itself. The management head and workers require internal cluster connectivity. Internet access is required only on the workstation for building artifacts that need external dependencies. The deployment uses the operator's existing SSH, Docker, and filesystem permissions.

After site provisioning, use a single management-head invocation per step for the selected profile or node list. Installation, host settings, updates, Ray operations, first-line diagnostics, and retry run from the head without a worker login. Site provisioning includes SSH access, Python, Docker, drivers, and host networking.

`cluster.py` is the operator entry point for cluster and transfer operations. The existing benchmark and inference entry points continue to launch campaigns and serving processes. The [offline builder and installer](../offline/README.md), [source release implementation](../offline/source_release.py), and [single-node Ray lifecycle implementation](../scripts/start_ray.sh) remain backends. [The fixed four-node launcher](../scripts/start_ray_node.sh) is superseded by the new inventory. Retire the manual operator instructions after parity checks pass. Keep legacy backend entry points callable where existing scripts, tests, or offline artifacts rely on them.

## Command tree

`cluster.py` uses `argparse`. Help shows the execution location, required inputs, defaults, and a working example for each command. Brackets indicate optional arguments. A sequence in braces indicates alternatives.

```text
cluster.py [--config FILE] [--profile NAME] [-h|--help]
├── build
│   ├── controller --output DIR
│   ├── bundle [--emulated] [--include-models] [OUTPUT_DIR]
│   └── patch --base REFERENCE_DIR --output DIR [--include-client-deps]
├── push
│   └── artifact SOURCE [--to HEAD_DIR | --disk LOCAL_DIR] [--check]
├── stage
│   └── artifact SOURCE [--check]
├── pull
│   ├── results HEAD_SOURCE [LOCAL_DEST] [--check]
│   └── sync [--dest LOCAL_RESULTS_ROOT] [--check]
├── install BUNDLE_DIR [--nodes NODE [NODE ...]] [--check]
├── configure [--nodes NODE [NODE ...]] [--check]
├── register BASE_BUNDLE [--nodes NODE [NODE ...]] [--check]
├── patch PATCH_DIR [--nodes NODE [NODE ...]] [--check]
├── start [--nodes NODE [NODE ...]] [--check]
├── restart [--nodes NODE [NODE ...]] [--check]
├── stop [--nodes NODE [NODE ...]] [--check]
└── status [--nodes NODE [NODE ...]]
```

- `build`, `push`, and `pull` run on the workstation. `stage`, `install`, `configure`, `register`, `patch`, and lifecycle commands run on the management head. `install` loads the image and prepares the client environment on each Spark. `build bundle` performs the image build on the workstation.
- `--config` defaults to `~/.config/dgx-cluster/cluster.toml`. Help and `build` work without an inventory. `--profile` defaults to `default_profile`. Profiles affect node operations. Transfer endpoints come from `controller`.
- Node operations default to all nodes in the selected profile. Explicit `--nodes` accepts unique IDs in that profile.
- `--check` performs the relevant read-only checks and prints the planned destinations, affected nodes, or conflicts. Use explicit read-only playbook tasks for this mode. Ansible's generic check mode skips commands that lack check-mode support. [Ansible command module](https://docs.ansible.com/projects/ansible/latest/collections/ansible/builtin/command_module.html)
- Exit codes are `0` for success or an idempotent no-op, `1` for failed, incomplete, or unsafe operations, and `2` for invalid invocation or configuration. A successful `status` query may report stopped nodes. Unreachable nodes or unresolved probes produce exit `1`. A bulk sync with only existing local names produces exit `0`.

## Inventory

Use TOML with a versioned schema and parse it with Python's `tomllib`. Distribute the sample with the controller. Ansible receives generated JSON inventory from this configuration. The first-party sample uses the four hosts and Ray IPv4 addresses in the [cluster setup guide](cluster-setup.md). The example SSH aliases, account paths, and writable shared directory are site-specific values to verify before use.

```toml
schema_version = 1
default_profile = "all"

[controller]
node = "gx10-00"
ssh_target = "spark-head"
shared_root = "/opt/shared/dgx-cluster"
results_root = "~/dgx-spark-llm-serving-benchmark/results"

[defaults]
source_dir = "~/dgx-spark-llm-serving-benchmark"
python = "/usr/bin/python3"
ray_port = 6379
container = "vllm-spark"
forks = 4
install_batch = 1

[defaults.env]
NCCL_IB_DISABLE = "0"
NCCL_SOCKET_IFNAME = "enP7s7"
GLOO_SOCKET_IFNAME = "enP7s7"

[nodes.gx10-00]
hostname = "gx10-00"
ray_ip = "10.65.0.129"

[nodes.gx10-01]
hostname = "gx10-01"
ssh_target = "gx10-01"
ray_ip = "10.65.0.130"

[nodes.gx10-02]
hostname = "gx10-02"
ssh_target = "gx10-02"
ray_ip = "10.65.0.131"

[nodes.gx10-03]
hostname = "gx10-03"
ssh_target = "gx10-03"
ray_ip = "10.65.0.132"

[profiles.all]
head = "gx10-00"
nodes = ["gx10-00", "gx10-01", "gx10-02", "gx10-03"]

[profiles.pair]
head = "gx10-01"
nodes = ["gx10-01", "gx10-02"]
```

- A profile has an ordered, nonempty node list and exactly one Ray head in that list. It may override `ray_port`. Nodes may override `source_dir`, `python`, and `container`. The controller is the only node that can omit its internal SSH destination.
- Validate node IDs, SSH destinations, unique normalized hostnames and Ray IPv4 addresses, ports, paths, positive concurrency values, and references before connecting. Reject unknown keys. Confirm the local short hostname matches the configured controller before running a playbook. Use `ansible_connection=local` for that host and `ansible_connection=ssh` for all other targets. Resolve each `~/` path under the executing account on the machine that owns it.
- Ray binds to each configured `ray_ip`. The Ray head and port determine the worker join endpoint. The controller passes the selected role, endpoint, container name, and port explicitly and diagnoses effective settings that conflict with the installed release. Multiple profiles may overlap in inventory. Concurrent Ray deployments must use disjoint nodes.
- The configuration stores SSH aliases or account destinations. SSH credentials, host keys, and connection options remain in the operator's OpenSSH configuration. Neither the inventory nor the release artifacts contain credentials.

### Host settings from the management head

- Put shared host settings in `[defaults.env]`. Override individual values under `[nodes.<id>.env]`. Accept only `HF_CACHE`, `CX_IFACE`, `NCCL_SOCKET_IFNAME`, `GLOO_SOCKET_IFNAME`, `NCCL_IB_DISABLE`, `NCCL_IB_HCA`, `NCCL_IB_GID_INDEX`, and `NCCL_NET_PLUGIN` in these tables. Values are literal strings. Resolve cache paths on the target node. Use the node's inventory address and container name for `RAY_NODE_IP` and `VLLM_CONTAINER`.
- `configure` uses Ansible to write those settings as literal, shell-quoted assignments in `.env.cluster` beside the installed harness's `.env` on each selected node. The shared environment loader for Ray and campaigns reads it after the local `.env` and before restoring caller-exported overrides. Preserve local `.env` and `.offline-runtime.env`. If a legacy harness lacks loader support, report the required harness update from the head. The install play passes the effective inventory `HF_CACHE` to the installer when loading bundled model content, so the extracted cache matches the location used at startup.
- `configure --check` reports drift and checks the target path, configured local address and interfaces, and cache access across the selection without writing. Use existing node-local probes where applicable. When settings change, require idle targets with Ray stopped, then atomically replace the generated file under the node's resource lock. An identical file is a no-op. Report unreachable nodes and failed checks by node. `start` and `restart` report stale managed settings and direct the operator to `configure`.

## Components and responsibilities

| Component | Interface and responsibility |
| --- | --- |
| `cluster.py` and `cluster_management/` | CLI, typed inventory, packaging and transfer commands, path validation, and operation summaries. Use the Python standard library on the workstation. |
| `cluster_management/ansible/` | Repository-owned playbooks, node operations, and one controller-side event callback. Use built-in Ansible modules and a pinned `ansible-playbook` executable. |
| `offline/build_bundle.sh` and `offline/install_offline.sh` | Full bundle production and node-local installation. Preserve build modes, optional model cache, target-platform checks, compression, builder cache, and image and wheel verification. Add staged installation and recovery to the existing installation backend. |
| `offline/source_release.py` | Source packaging, receipts, environment verification, source transactions, and rollback. Add a full snapshot update format with runtime compatibility checks. Preserve legacy delta support for existing artifacts. |
| `scripts/start_ray.sh` and existing runtime probes | Node-local Docker and Ray operations, resource locking, runtime identity and network validation. Extend node-local inspection and ownership checks where required by the CLI. |

Invoke Ansible as a subprocess with an explicit bundled `ansible.cfg`, generated inventory, and validated JSON arguments. Run the configured Python interpreter and `ansible.builtin.command` with `argv` and an explicit working directory. Use built-in assertions, retries, waits, and batching for orchestration. Keep remote execution, host selection, and retries of read-only probes in Ansible. Use OpenSSH and rsync for the workstation-to-head boundary and host-local copies for mounted media. The Ansible installation requires built-in modules only. [Ansible inventory](https://docs.ansible.com/projects/ansible/latest/inventory_guide/intro_inventory.html) · [Ansible error handling](https://docs.ansible.com/projects/ansible/latest/playbook_guide/playbooks_error_handling.html)

## Artifacts and transfers

| Artifact | Contents | Produced by |
| --- | --- | --- |
| Controller release | Controller source and playbooks, setup script, sample inventory, locked Ansible dependencies, ARM64 wheels, and `SHA256SUMS`. | `build controller` |
| Full bundle | Existing offline source snapshot, vLLM/Ray image, client wheelhouse, release metadata and checksums, and optional model cache archive. | `build bundle` |
| Source snapshot update | Every managed source path in the intended target tree, a complete target manifest, required and resulting runtime identities, and checksums. An optional client update contains a full locked replacement wheelhouse. | `build patch` |

### Controller releases

- `build controller` copies the management CLI and playbooks into one release directory with the pinned `ansible-core` wheelhouse for ARM64 Python 3.12. The installed CLI and Ansible run from that directory. Playbooks invoke the node-local harness backends for harness operations. Harness bundles and source patches exclude the controller files.
- On the management head, `install-controller.sh` verifies `SHA256SUMS`, copies the release into a fresh directory under `~/.local/share/dgx-cluster/releases/`, and creates an offline virtual environment inside that directory. It checks the installed Ansible executable before atomically replacing the `~/.local/bin/cluster.py` symlink. Use the same copy and install procedure for each controller release.
- Keep the operator's inventory in `~/.config/dgx-cluster/` and management logs in `~/.local/state/dgx-cluster/`. The controller uses its own Ansible environment. Harness installs and patches operate on the harness source and client environment. Controller installs operate only on the controller files, controller environment, and launcher.

### Push and stage

- `push artifact` verifies the artifact's format, identity, and checksums. It places `SOURCE` under its basename in the configured shared root by default. `--to` targets another head directory. `--disk` targets an already mounted local directory on the workstation and bypasses SSH. The choices are mutually exclusive.
- `stage artifact` imports an artifact visible to the management head into the configured shared root. Use it when the disk or incoming path is visible only to the head. If the source is already a verified published item in that root, report success without copying.
- Transfer into private staging on the destination filesystem. Verify the staged manifest, then publish with an atomic no-replace operation. Accept a previously published artifact with identical verified content as a no-op. A conflicting final name fails and identifies the destination. A resumable partial transfer stays outside the published name and is reused only for the same source and expected manifest.
- `install`, `register`, and `patch` require a verified artifact readable at the same resolved shared path on every selected host. Confirm the mount and manifest identity on all selected hosts before applying. Run each installer against that shared artifact. Limit concurrent large image reads via `install_batch`.

### Pull and sync

| Invocation | Source | Destination |
| --- | --- | --- |
| `pull results RUN` | Directory under the head's configured results root, or an absolute head-visible results directory | `./<basename-of-RUN>` in the workstation's current directory |
| `pull results RUN LOCAL_DEST` | Same source selection | Exactly `LOCAL_DEST` |
| `pull sync` | Immediate child directories of the head's configured results root | Missing child names under `<development-checkout>/results` |
| `pull sync --dest LOCAL_ROOT` | Same source selection | Missing child names under `LOCAL_ROOT` |

- An existing file, directory, or symlink at an explicit destination is a conflict. In bulk sync, an existing local child of any type skips the entire remote child name. Report skipped names. Require an explicit pull to a different path to retrieve another copy of a skipped run. Exclude transfer staging directories from discovery and skip child symlinks. Preserve the source layout including nested manifests, logs, and hidden files. Copy results as data without regenerating or modifying any file.
- List remote directory names through a structured, read-only helper on the management head. Capture the source inventory before transfer. Use rsync into a private sibling of the final destination. Compare the staged inventory and SHA-256 file hashes with the source and confirm the source inventory stayed stable through the transfer. Reuse private partial files only after revalidating the source. A changed, unreadable, or vanishing source fails that item and leaves its final path absent. Bulk sync continues independent items and reports any failures.
- Publish a completed file or directory with an atomic no-replace rename on the receiving filesystem. Reject an unsupported destination filesystem before transferring. This protects a path created concurrently after the initial existence check. Preserve ordinary file modes and modification times where supported. Preserve relative in-tree symlinks where supported and reject links that escape the transferred tree and unsupported special files. Keep transfer receipts outside result directories.
- Pull finished experiments for archival use. A captured stable directory without a campaign seal can be copied and is reported as unsealed. A successful transfer verifies the copy's bytes and does not certify campaign completion. Result transfers require no worker access. [Campaign output and seal](campaign-runbook.md) · [rsync transport and protected arguments](https://download.samba.org/pub/rsync/rsync.1)
- Campaigns on an alternate Ray head need a management-head-visible output path for workstation retrieval. Use a shared results directory as `controller.results_root` and an absolute campaign `OUT_DIR` within it. The existing campaign scripts control where they write results. `pull sync` always uses the configured root.

## Release compatibility and transactions

Use the existing source inventory and receipt schema where possible. Version the added fields. An artifact digest verifies bytes in transit. A runtime identity verifies what is installed.

| Compatibility field | Required comparison |
| --- | --- |
| Docker image and Ray | Expected ARM64 platform, Ray pin, image config or manifest identity, and the normalized image content fingerprint when usable across Docker stores. Verify the effective local image using Docker inspection. Keep the node-local image ID in `.offline-runtime.env`. |
| Client dependencies | Python implementation, major and minor version, client lock digest, wheelhouse hashes in the ledger, and the actual installed distribution inventory and environment checks. |
| Image build inputs | Content hashes of the Dockerfile, Ray constraints, and runtime defaults from the packaged release. Reject a patch whose Docker or Ray inputs differ from its declared runtime baseline. |
| Managed source | Target source manifest and hash. Use the node's current registered source manifest to compute changes and deletions. Record the node's actual prior source identity in its journal. |

- `build patch --base REFERENCE_DIR` accepts a full bundle or a previous source snapshot update. Validate the reference artifact and use its resulting runtime identities as the new patch's requirements. Compare material identities such as the image fingerprint, Ray pin, Python ABI, and client lock digest. The installed source can come from any registered release that meets those requirements. Legacy delta packages still require their exact source baseline.
- A source snapshot converges previously managed paths to the target manifest, including upstream deletions. Preserve node-local `.env`, results, caches, release state, and unrelated untracked paths. Report and refuse collisions that would replace locally modified managed content or an unrelated path. Preserve evidence and require resolution before retrying.
- A source-only patch records the same required and resulting runtime and carries no wheels. With `--include-client-deps`, verify the prior client runtime on the node and record the replacement lock and wheelhouse hashes as the resulting runtime. Prepare a full replacement ARM64 wheelhouse on the workstation. Create and verify a fresh client environment offline on each node, so removed dependencies disappear. Save the resulting client identity in the node receipt. A later source-only patch can use this patch artifact as its reference. Changes to the image, Ray pin, image inputs, or target Python require the full bundle. Record model archive identity when present. Model selection and availability checks remain with the benchmark preflights.
- `register` verifies a legacy installation's live runtime against the supplied reference bundle. When a legacy receipt exists, verify the installed source against that receipt, including source from prior delta updates. For an installation without a receipt, verify its source against the bundle. Record compatibility data and retain the verified source identity. An unverifiable legacy installation requires a full install. Legacy bundle verification retains its existing digest rules. [Release receipts and source patch behavior](../offline/README.md#source-only-updates) · [Image content fingerprint](../scripts/ray_image_fingerprint.py)
- `install` and `patch` require the affected Ray containers and benchmark workloads to be stopped. Perform all-node read-only preflight before starting writes. Recheck local state under the repository resource lock immediately before mutation. Use the same lock path the benchmark uses. Reuse the installation lock and journal for source activation. Serialize controller mutations with a private controller lock. Avoid holding a controller-side GPU lock across remote tasks. Serialize node operations when the site shares the benchmark lock across hosts. [Resource lock contract](campaign-runbook.md#resource-locking-and-idle-checks)
- Prepare source and its environment before activation. For a full bundle, verify and load the image by immutable identity. Stage optional model contents and import into the configured cache with content-verified, no-clobber writes. Keep valid pre-existing caches and node-local overrides. Partial operational failures can leave newly cached content available for retry.
- All package installations on the Sparks use the transferred wheelhouses. Ray starts from a verified local image with Docker's pull policy set to `never`. Missing dependencies or images produce an error that identifies the required artifact.
- Create replacement virtual environments at permanent node-local paths under the excluded installation state. Keep the existing `.venv` entry point, switching it under the journal. Record and retain an existing physical `.venv` directory for restoration at its original path. Avoid moving a replacement virtual environment after creation. Publish the managed source, `.offline-runtime.env`, environment selection, and receipt as one recoverable node transaction. Keep the journal until all checks pass. [Existing environment activation](../scripts/activate.sh)
- A batch failure stops later mutations, preserves successful receipts, and records failed, unreachable, and unreached nodes. The node-local backend recovers interrupted transactions before writing. On retry, verify and skip nodes that already match the patch's target source and resulting runtime. Require the patch's input runtime on the remaining nodes. Refuse activation of an incompatible mixed release. To redeploy a prior release, use `install` with a known-good bundle and apply the required dependency and source updates. Preserve caches and results during recovery.

## Ray lifecycle

| Command | Behavior |
| --- | --- |
| `start` | Preflight the intended profile and selected targets. Start and confirm the head before workers. For a worker-only request, require an already healthy compatible head. Leave conforming running containers in place. On mismatch, report the owned container's drift and direct the operator to `restart` or the conflicting configuration. |
| `stop` | Stop selected workers before the head. A stopped or absent owned container is a no-op. Verify the intended container is gone and report Docker failures. Reject a head stop that leaves attached workers outside the selection. |
| `restart` | Preflight stop and start before removing containers. Stop and then start the selected topology using the same ordering rules. A worker-only restart leaves the head running. Reject a head restart unless all attached workers are selected. |
| `status` | Report SSH reachability, installed source and runtime IDs, host settings drift, container state, role and endpoint, and observed live Ray membership. Query the Ray head as a read-only dependency for worker-only selection. Record stopped, mismatched, and unreachable states separately. |

Identify managed containers by inspected name, role, endpoint, and release identity. Add ownership labels to new launches and use an equivalent inspection for legacy containers. Decline operations on ownership ambiguity, unexpected peers, or unverifiable membership that would make a head stop or restart unsafe. Before a start or restart, verify release compatibility with participating nodes, including running peers. Require live Ray node IPs and resources to match the expected post-operation membership within a bounded timeout. The full-profile start expects the configured head and all configured workers. Membership validation reports control-plane readiness. The existing benchmark preflights verify NCCL and serving behavior. [Ray startup](../scripts/start_ray.sh) · [Cluster setup checks](cluster-setup.md)

## Logs and operation state

- Allocate a unique operation ID for the logs and persist the requested command, config digest, selected profile and nodes, artifact identity, start and end UTC timestamps, controller version, Ansible version when used, and per-node results. Keep management records under `~/.local/state/dgx-cluster/` on the invoking machine. Keep install and patch recovery journals on the affected nodes.
- The Ansible callback captures host, phase, task, result state, exit status, stdout, and stderr per event. Save stdout and stderr in private per-node logs. Print grouped sections in profile order after execution, with the failing phase and log locations. Record skipped and unreachable nodes separately. Missing completion events count as an incomplete run even if the process exits successfully.
- While commands run, print phase progress without interleaving node stdout. Error output identifies the node, reason, and applicable retry command. Transfer logs list copied, skipped, and failed paths. Keep credentials and effective secret values out of command arguments, diagnostics, receipts, and artifacts.
