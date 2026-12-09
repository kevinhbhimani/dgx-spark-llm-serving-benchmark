# DGX Spark cluster management final validation

The implementation is merged into `cluster-manage` at `fdbec1d`. The remaining gates cover the bundled Ansible executable, the ARM64 controller install, real transfer filesystems, and site operations. Use the command sequences in the [operator runbook](cluster-management-runbook.md) and the acceptance criteria in the [implementation plan](cluster-management-plan.md#verification-and-rollout-gates).

## Recorded checks

| Check | Result |
| --- | --- |
| Focused tests on the implementation revision | 228 passed. The suite covers the controller, transfer fixtures, release transactions, Ray lifecycle fixtures, and existing offline and readiness tests. |
| Full unittest discovery before the final integration fix | 427 tests ran with 3 failures and 16 errors. The same 19 tests failed on `a3b6c54`, the starting revision. |
| Baseline failure causes | 18 tests reported mismatches between the installed test environment and `requirements.lock`. The remaining `test_run_job_contract` failure tried to load the inherited `/poison/experiment.yaml` path. |
| Static checks | CLI help, sample inventory parsing, Python compilation, Bash syntax, YAML parsing, and Git whitespace checks passed. |
| Bootstrap fixtures | A substituted Buildx export exercised controller packaging and checksum validation. A simulated controller upgrade preserved the inventory and kept the working launcher after an injected install failure. |

## Final candidate checks

- [ ] Run the full suite on the final candidate with the client dependencies from `requirements.lock` in a separate test environment. Recheck any remaining failures against `a3b6c54` in that same environment. Record the disposition of inherited failures separately from cluster management regressions.
- [ ] Run both bundled playbooks with `ansible-playbook --syntax-check` using the pinned executable, bundled `ansible.cfg`, generated inventory, and the phase variables for each play. YAML parsing alone does not exercise Ansible templating, callbacks, or module execution.
- [ ] Execute the playbooks with fixture targets. Verify that a stopped node can return successful `status`, an unreachable node returns exit 1, and missing completion events count as incomplete. Verify that a failed preflight prevents mutation and that the logs identify successful, failed, unreachable, and unreached nodes in profile order.
- [ ] Confirm the sample inventory and all runbook examples match the final CLI. Run `git diff --check` on the candidate changes.

From the repository root, set `TEST_PYTHON` to the interpreter in the locked test environment and run the focused suite and full discovery.

```bash
PYTHONPATH=tests "$TEST_PYTHON" -m unittest \
  test_cluster_controller test_cluster_lifecycle test_cluster_release test_cluster_transfers \
  test_offline_bundle test_source_release test_release_core test_release_readiness \
  test_cluster_topology test_campaign_readiness test_preflight_hardening test_rdma_readiness \
  test_image_identity test_activation
"$TEST_PYTHON" -m unittest discover -s tests
```

## ARM64 controller bootstrap

- [ ] Build a controller release on x86 with ARM64 Buildx support. Save the build output, `controller-release.json`, generated wheel lock, and `SHA256SUMS` digest. Confirm the build installs the hash-locked wheelhouse with networking disabled.
- [ ] Install the release into a user-writable ARM64 CPython 3.12 home directory with networking disabled. Verify the launcher, bundled Ansible version, sample inventory, and a live local probe through the installed controller.
- [ ] Install a second valid release. Verify that the launcher switches, the previous release remains available, and the operator inventory and harness environment retain their contents. Test a missing or corrupt wheel and an incompatible Python in a disposable environment. Confirm each failure preserves the working launcher.
- [ ] Verify that a harness install and patch preserve the controller release, its Ansible environment, and the launcher target.

## Transfers and read-only site pilot

- [ ] On the management head, run `status` for the head and one worker under the site account. Confirm the head uses a local connection and the worker uses the configured SSH identity. Check the configured Python executable, Docker access, and the same resolved shared path from both hosts.
- [ ] Push an artifact over the actual SSH and rsync connection. Push a second artifact to the mounted disk and stage it on the head. Confirm each published artifact has the expected `SHA256SUMS` digest and is readable at the same path on every selected node. Check that an identical repeat succeeds and a conflicting destination is preserved.
- [ ] Confirm the site's disk, shared storage, and workstation result destinations support private staging and atomic no-replace rename. Use disposable paths for interrupted transfers and collisions. Verify that a retry resumes into private staging and publishes only after verification.
- [ ] Exercise implicit and explicit `pull results`, `pull sync`, and the transfer previews with synthetic result directories. Compare file hashes and layout, including hidden files, nested manifests, and relative in-tree links. Verify that sync skips an existing name wholesale, continues independent items after a failure, and copies the missing item on retry. A changing source or concurrent destination collision must preserve the existing data and publish no partial result.

## Harness release and recovery

- [ ] Build and install a compatible full bundle using the planned workstation build mode. Verify the local image identity, Ray pin, installed client distributions, source receipt, and `.venv` entry point. If the site ships bundled models, test a designated cache fixture and verify that `HF_CACHE` points to the configured cache and existing valid objects retain their contents.
- [ ] Apply one source snapshot to two registered source baselines with equivalent runtimes. Compare the final source hashes. Verify upstream deletions, preservation of local environment files and results, and refusal to overwrite a locally modified managed file or an unrelated path.
- [ ] Apply a dependency update that removes a package. Verify the resulting distribution inventory and retry the same artifact. Build a source-only follow-on patch using that artifact as its reference. Confirm it carries no wheels, keeps the installed client environment, and rejects a node on the old client lock.
- [ ] Register an install after a legacy source delta using its compatible original bundle. Verify the actual source against the legacy receipt and the live runtime against the bundle.
- [ ] On disposable targets, verify the reported errors for a wrong image or Python version, a bad client lock, a stale receipt, an unavailable shared artifact, a busy resource lock, and insufficient disk space. Interrupt one node's activation and retry the profile. Confirm journal recovery on the interrupted node and verification of previously completed nodes. Redeploy the designated prior bundle and snapshot sequence.

## Authorized Ray smoke and operator migration

- [ ] Obtain separate authorization for site mutation and GPU activity. Use an idle profile and designated artifacts for the smoke test. Keep benchmark campaigns separate.
- [ ] From the management head, verify `configure --check` reports drift without writing. Apply a shared setting and a node override, then confirm a no-op reapply. Check that `.env` and `.offline-runtime.env` retain their contents and caller-exported overrides still take precedence.
- [ ] Start the full profile and a two-node alternate-head profile. Verify the head is ready before workers join and that live IPs and GPU resources match the profile. The current probe expects one advertised GPU per Spark. Repeat `start` and verify the conforming container IDs are retained.
- [ ] Add a preprovisioned worker through inventory, install, configure, and start. Verify membership, restart that worker alone, and confirm the head remains running. Attempt a head-only restart while other workers are attached and verify that it fails before changing containers. Verify ordered shutdown and retry from the management head.
- [ ] After site parity passes, update routine deployment and Ray lifecycle instructions in [cluster setup](cluster-setup.md), [new Spark setup](new-spark-setup.md), and the [campaign runbook](campaign-runbook.md). Mark [the fixed node wrapper](../scripts/start_ray_node.sh) deprecated after checking its callers. Retain the callable offline and Ray backends used by existing scripts and artifacts.

## Evidence for final sign-off

- Record the exact revision, working-tree state, sanitized inventory and digest, command lines, UTC timestamps, exit codes, and any deviations.
- Record controller and artifact digests, Ansible and Python versions, image and Ray identities, client lock and source hashes, host and network topology, and observed Ray membership.
- Retain operation IDs and log paths under `~/.local/state/dgx-cluster/` with the gate outcomes. Mark unavailable values as unknown. Keep credentials and raw benchmark results out of the validation record.
