# DGX Spark cluster management implementation plan

The project delivers the [cluster management specification](cluster-management-spec.md) and its [operator runbook](cluster-management-runbook.md). After site provisioning, run worker setup, routine operations, diagnostics, and retries from the management head. Each command applies to the selected profile or node list through Ansible. Benchmark entry points, serving policy, workload definitions, and result paths stay with the existing experiment scripts.

## Phase 1. CLI, configuration, and controller bootstrap

1. Add `cluster.py` and a narrowly scoped `cluster_management/` package. Implement help, typed command arguments, location rules, path expansion, and TOML inventory validation. Add the four-node example, profile selection, and shared host settings with per-node overrides.
2. Package the controller source, playbooks, sample inventory, installer, and Ansible wheelhouse as one directory with `SHA256SUMS`. Exclude controller files from harness bundles and source patches. On the head, copy the verified release to a fresh directory under `~/.local/share/dgx-cluster/releases/`, install Ansible into its own virtual environment there, and update the launcher symlink after verification. Keep the operator's inventory outside the release directory.
3. Use Buildx and ARM64 Python 3.12 to collect the pinned, hash-checked wheels for `ansible-core` and its dependencies. Verify an install with networking disabled.
4. Create inventory generation for Ansible's local and SSH connections. Implement a read-only host and runtime probe through the pinned playbook executable. Capture events by node and confirm that failed and unreachable nodes yield the documented exit statuses.

Acceptance requires a verified offline install into a user-writable home directory on ARM64 Python 3.12, a TOML sample that resolves one local host and three SSH hosts, and specific errors for invalid inventory, missing wheels, and incompatible Python. Install a second controller release while preserving the operator's inventory and the harness environment. Verify that a failed controller install leaves the launcher pointing at the working release and that a harness install or patch leaves the controller files and environment intact.

## Phase 2. Artifact transfer and result retrieval

1. Implement `push artifact` to the head or a mounted disk and `stage artifact` on the head. Reuse the same staging, content verification, and no-replace publication rules. Preserve the repository's full bundle layout.
2. Implement the structured head-side result listing and source verification command used by `pull`. Use fixed remote command entry points and typed arguments. Treat remote metadata, path names, receipts, and archives as validated inputs. Keep source directories read-only during transfer.
3. Implement result pulls with an implicit destination, explicit destination, and missing-directory sync. Preserve staging on recoverable interruption and verify before publication.
4. Record transfer outcomes and source identities outside raw result trees. Exercise the external-disk workflow through a local mounted or temporary fixture.

Acceptance requires all result pull forms to preserve files and layout, skip an existing same-name sync directory wholesale, reject explicit and concurrent destination collisions, and leave no final directory after a truncated or unstable transfer. Test successful and failing runs inside one sync invocation and retry just the missing run. Use synthetic fixture results.

## Phase 3. Bundle installation and cross-baseline updates

1. Wrap the existing bundle builder with `cluster.py build bundle`. Preserve emulated and native modes, current environment overrides, target validation, existing output defaults, and the optional model cache.
2. Record required and resulting runtime identities in snapshot manifests. Accept a verified full bundle or prior snapshot as the build reference. Use each node's registered source baseline to derive changes and deletions. Register legacy installs by verifying the live runtime against the bundle and the source against its current receipt when available. Preserve existing delta parsing and rollback compatibility.
3. Implement the optional offline client update using the target architecture and full locked replacement wheelhouse. Verify the resulting client environment and record its identity in the installed receipt. Extend the installer to prepare source, load and inspect the image, build the client environment, and activate a recoverable transaction without overwriting experiment outputs or local configuration. Preserve the legacy `.venv` entry point.
4. Implement Ansible preflight, install, register, and patch plays. Preflight the entire selection, use the shared artifact from each host, serialize writes where resource locks require it, and report per-node results and expected identities. Verify and skip nodes already at the target when retrying.

Acceptance requires two different registered source baselines with equivalent material runtimes to accept the same snapshot and converge to the target manifest. A changed image, incompatible Python, invalid client lock, stale receipt, modified managed file, unavailable shared mount, busy campaign, or insufficient disk space must produce a specific error. Verify node-local journal recovery, partial rollout retry, redeployment of a prior bundle, and host dependency removal using fixtures.

Apply a client dependency update, then build and apply a source-only patch referencing that update. Verify that the follow-on patch carries no wheels, preserves the installed client environment, and rejects nodes still on the old client lock. Verify that retrying the dependency update accepts nodes already at the resulting source and runtime. Test registration of a node previously updated with a legacy delta.

## Phase 4. Head-managed host settings, Ray lifecycle, and migration

1. Add `configure` and `configure --check` to the management head. Render shared and per-node inventory values into each installed harness's `.env.cluster`. Extend the existing environment loader to apply those settings while preserving local files and caller-exported overrides. Pass the inventory cache path during bundle installation when provided.
2. Route `start`, `restart`, `stop`, and `status` through the existing Ray launcher and read-only probes. Report host settings drift and access failures from the head. Add a reliable node-local stop result check and preserve image and host provenance emitted by the launcher.
3. Gate worker startup on head readiness. Verify observed live node IPs and GPU resources. Guard head operations against workers outside the selection, unowned containers, unavailable membership, and incompatible releases. Buffer each node's stdout and stderr and print them by profile order.
4. Test an all-node profile, a two-node alternate-head profile, and one-worker restart. Verify that a repeated `start` keeps a conforming container in place and that a head-only restart reports attached workers outside its selection before changing container state.
5. After acceptance, replace routine per-host deployment and lifecycle instructions in the cluster setup, new Spark setup, and campaign runbooks with management-head commands. Mark the hardcoded node wrapper deprecated. Keep the existing builder, installer, patcher, and local launcher callable as backends. Check existing benchmark scripts, offline artifacts, tests, and fingerprint inputs before removing any legacy entry point.

Acceptance requires adding a preprovisioned Spark to the inventory, installing and configuring it, checking its status, joining it to Ray, and retrying a failed operation from the management head without an interactive worker login. Verify a shared setting, a per-node override, a no-op reapply, a read-only preview, and preservation of existing `.env` files and caller overrides. Verify ordered lifecycle actions, deterministic node logs, and unchanged campaign entry points.

## Verification and rollout gates

| Gate | Procedure | Pass condition |
| --- | --- | --- |
| Local preflight | Run existing relevant offline bundle, topology, and Ray readiness tests. Run CLI help, config parsing, and Ansible playbook syntax checks. | Existing behaviors pass. The sample inventory, CLI tree, and runbook invocations match the implemented interfaces. |
| Offline bootstrap | Export the locked ARM64 wheelhouse on x86, install it with networking disabled, and run the installed controller with a local test inventory. | Version and lock are recorded. No package index, registry, administrator access, or worker-side Ansible installation is required on the target. |
| Transfer and rollout tests | Use temporary directories, fixture hosts or substituted command outputs, injected loss of connectivity, and interrupted installation state. | Collision cases preserve existing data. Failed preflight prevents writes. Retrying a partial rollout recovers interrupted node transactions and verifies previously completed nodes. |
| Site read-only pilot | From the management head, query the head and one worker and inspect the active SSH identity, Python interpreter, Docker permissions, and chosen shared path. | Required reachability and permissions are confirmed with the existing user account. |
| Site lifecycle smoke | After separate authorization, use an idle profile and a designated compatible bundle. Run install, configure, snapshot update, start, status, restart, and stop from the management head. | Expected members join, recorded runtimes and host settings match, and the selected containers stop. The procedure completes without opening a worker terminal. |

Keep live smoke work separate from benchmark campaigns. Record revision and working-tree state, bootstrap lock and artifact digests, target configuration, commands, host/runtime identities, UTC timestamps, and failures. Use fixture data for automated transfer checks. Site lifecycle smoke and GPU work require explicit authorization.
