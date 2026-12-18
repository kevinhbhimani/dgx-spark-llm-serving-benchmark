"""Deploy an existing artifact through separate management-head gates."""

from __future__ import annotations

import hashlib
import os
import shlex
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .ansible_runner import AnsibleRunner
from .inventory import Inventory, Profile, load_inventory
from .lifecycle import operate
from .operation import Operation, timestamp
from .release import prepare_release


def run_deploy(
    root: Path, inventory: Inventory, profile: Profile, selected: tuple[str, ...], operation: Operation,
    *, config: Path, profile_name: str, artifact: Path, is_check: bool, requested_profile: str | None = None,
) -> bool:
    launcher = [str(root / "cluster.py"), "--config", str(config.expanduser().absolute()), "--profile", profile_name]
    node_options = ["--nodes", *selected]
    gates: list[dict[str, str]] = []
    operation.record.update(deployment_mode="check" if is_check else "apply", deployment_gates=gates)

    @contextmanager
    def gate(name: str, *retry_arguments: str) -> Iterator[None]:
        retry = shlex.join([*launcher, *retry_arguments])
        record = {"name": name, "status": "running", "started_utc": timestamp(), "retry": retry}
        gates.append(record)
        operation.save()
        print(f"[deploy] {name} started", flush=True)
        try:
            yield
        except (Exception, KeyboardInterrupt) as error:
            status = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
            record.update(status=status, error=str(error))
            print(f"[deploy] {name} {status}. Retry this gate after resolving the issue:", flush=True)
            print(f"  {retry}", flush=True)
            raise
        else:
            record["status"] = "passed"
            print(f"[deploy] {name} passed", flush=True)
        finally:
            record["ended_utc"] = timestamp()
            operation.save()

    print(f"[deploy] {'Checking' if is_check else 'Deploying to'} profile {profile_name} ({', '.join(selected)})",
          flush=True)
    with gate("prepare", "deploy", "--check", *node_options, "--", str(artifact)):
        release = prepare_release(root, inventory, selected, artifact, operation)
        operation.record["release_command"] = release.command
        runner = AnsibleRunner(root, inventory, profile, operation)
        target_inventory, target_profile, target_nodes = inventory, profile, selected
        target_runner = runner
        configuration = None
        removable_nodes: frozenset[str] = frozenset()
        proposed = release.artifact / "cluster.toml"
        changes_inventory = proposed.is_file() and hashlib.sha256(proposed.read_bytes()).hexdigest() != inventory.digest
        if release.is_config or changes_inventory:
            if selected != profile.nodes:
                raise ValueError("Config deployments require the entire previous profile")
            configuration = proposed
            target_inventory = load_inventory(configuration)
            target_inventory.require_management_head()
            target_name, target_profile, target_nodes = target_inventory.select(requested_profile, None)
            if Path(target_inventory.controller.shared_root).expanduser().resolve() != Path(
                inventory.controller.shared_root
            ).expanduser().resolve():
                raise ValueError("Config deployment must keep the shared artifact root")
            release = prepare_release(root, target_inventory, target_nodes, release.artifact, operation)
            target_runner = AnsibleRunner(root, target_inventory, target_profile, operation, phase_namespace="target")
            target_hosts = {target_inventory.nodes[node_id].hostname for node_id in target_nodes}
            removable_nodes = frozenset(
                node_id for node_id in selected if node_id != profile.head
                and inventory.nodes[node_id].hostname not in target_hosts
            )
            if requested_profile is None:
                launcher = launcher[:-2]
            operation.record.update(target_profile=target_name, target_nodes=target_nodes,
                                    target_config_digest=target_inventory.digest)
            print(f"[deploy] Target profile {target_name} ({', '.join(target_nodes)})", flush=True)
            if release.is_config:
                operate(target_runner, target_inventory, target_profile, target_nodes, "configure", True)
                if not release.run_phase(target_runner, is_check=True):
                    raise ValueError("config preflight did not pass on all proposed nodes")
        print(f"[deploy] Planned gates: stop, {release.command} preflight, {release.command}, configure, start",
              flush=True)

    try:
        stop_options = ["--check"] if is_check else []
        with gate("stop check" if is_check else "stop", "stop", *stop_options, *node_options):
            operate(runner, inventory, profile, selected, "stop", is_check, requires_running_head=True,
                    removable_nodes=removable_nodes)
        if is_check:
            print(f"[deploy] Preview complete. {release.command} preflight runs after stop. "
                  "Release, settings, and startup checks run at their apply gates.", flush=True)
            return True

        retry = ("deploy", str(release.artifact)) if configuration is not None else (
            release.command, str(release.artifact), *node_options)
        preflight_retry = retry if configuration is not None else (
            release.command, str(release.artifact), "--check", *node_options)
        with gate(f"{release.command} preflight", *preflight_retry):
            if not release.run_phase(target_runner, is_check=True):
                raise ValueError(f"{release.command} preflight did not pass on all selected nodes")
        with gate(release.command, *retry):
            if not release.run_phase(target_runner, is_check=False):
                raise ValueError(f"{release.command} failed or was incomplete on the selected nodes")
        with gate("configure", *(retry if configuration is not None else ("configure", *node_options))):
            operate(target_runner, target_inventory, target_profile, target_nodes, "configure", False)
            if configuration is not None:
                destination = config.expanduser().resolve(strict=True)
                contents = configuration.read_bytes()
                if hashlib.sha256(contents).hexdigest() != target_inventory.digest:
                    raise ValueError("shared inventory changed during deployment")
                if hashlib.sha256(destination.read_bytes()).hexdigest() != inventory.digest:
                    raise ValueError("active inventory changed during deployment")
                with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
                    staged = Path(handle.name)
                    try:
                        handle.write(contents)
                        handle.flush()
                        os.fsync(handle.fileno())
                        handle.close()
                        staged.replace(destination)
                    finally:
                        staged.unlink(missing_ok=True)
        with gate("start", *(retry if configuration is not None else ("start", *node_options))):
            operate(target_runner, target_inventory, target_profile, target_nodes, "start", False)
        return True
    finally:
        runner.summarize(include_success_output=False)
        if target_runner is not runner:
            target_runner.summarize(include_success_output=False)
