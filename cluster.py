#!/usr/bin/env python3
"""Manage the offline DGX Spark cluster and its artifact transfers."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

from cluster_management.ansible_runner import AnsibleRunner
from cluster_management.inventory import DEFAULT_CONFIG, Inventory, InventoryError, Profile, load_inventory
from cluster_management.operation import Operation, controller_lock

ROOT = Path(__file__).resolve().parent
RELEASE_COMMANDS = frozenset({"install", "register", "patch"})
HEAD_COMMANDS = RELEASE_COMMANDS | {"stage", "configure", "start", "restart", "stop", "status"}
CHECK_HELP = "Preview paths and run read-only checks"


class Options(argparse.Namespace):
    config: Path
    profile: str | None
    command: str
    action: str
    artifact: Path
    check: bool
    nodes: list[str] | None
    source: str
    output: Path | None
    base: Path
    emulated: bool
    include_models: bool
    include_client_deps: bool
    to: str | None
    disk: Path | None
    destination: Path | None


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        description="Build and transfer on the workstation. Manage the inventory on the offline management head.",
    )
    cli.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help=f"TOML inventory (default {DEFAULT_CONFIG})")
    cli.add_argument("--profile", metavar="NAME", help="Node profile (default default_profile from inventory)")
    commands = cli.add_subparsers(dest="command", required=True)

    build = commands.add_parser("build", help="Build release artifacts on the workstation")
    builds = build.add_subparsers(dest="action", required=True)
    controller = builds.add_parser(
        "controller", description="On the workstation, export the ARM64 Python 3.12 controller and wheels.",
        epilog="Example: cluster.py build controller --output ~/artifacts/controller-001",
    )
    controller.add_argument("--output", type=Path, required=True, help="Fresh controller release directory")
    bundle = builds.add_parser(
        "bundle", description="On the workstation, build the full offline harness bundle.",
        epilog="Example: cluster.py build bundle --emulated ~/artifacts/bundle-001",
    )
    bundle.add_argument("--emulated", action="store_true", help="Use Buildx ARM64 emulation on x86")
    bundle.add_argument("--include-models", action="store_true", help="Include the configured model cache")
    bundle.add_argument("output", metavar="OUTPUT_DIR", type=Path, nargs="?", help="Default offline/offline-bundle")
    patch = builds.add_parser(
        "patch", description="On the workstation, build a source snapshot compatible with a retained artifact.",
        epilog="Example: cluster.py build patch --base ~/artifacts/bundle-001 --output ~/artifacts/harness-002",
    )
    patch.add_argument("--base", type=Path, required=True, help="Verified reference bundle or snapshot")
    patch.add_argument("--output", type=Path, required=True, help="Fresh snapshot directory")
    patch.add_argument("--include-client-deps", action="store_true", help="Bundle a replacement client wheelhouse")

    push = commands.add_parser("push", help="Publish artifacts from the workstation")
    push_artifact = push.add_subparsers(dest="action", required=True).add_parser(
        "artifact", description="On the workstation, publish an artifact to the head or mounted disk.",
        epilog="Example: cluster.py push artifact ~/artifacts/bundle-001 --disk /media/transfer",
    )
    push_artifact.add_argument("source", metavar="SOURCE", help="Local artifact directory")
    push_destinations = push_artifact.add_mutually_exclusive_group()
    push_destinations.add_argument("--to", metavar="HEAD_DIR", help="Destination on the head (default shared_root)")
    push_destinations.add_argument("--disk", type=Path, metavar="LOCAL_DIR", help="Mounted disk directory")
    push_artifact.add_argument("--check", action="store_true", help=CHECK_HELP)

    stage = commands.add_parser("stage", help="Import artifacts on the management head")
    stage_artifact = stage.add_subparsers(dest="action", required=True).add_parser(
        "artifact", description="On the head, publish a head-visible artifact under shared_root.",
        epilog="Example: cluster.py stage artifact /media/transfer/bundle-001",
    )
    stage_artifact.add_argument("source", metavar="SOURCE", help="Head-visible artifact directory")
    stage_artifact.add_argument("--check", action="store_true", help=CHECK_HELP)

    pull = commands.add_parser("pull", help="Retrieve results on the workstation")
    pulls = pull.add_subparsers(dest="action", required=True)
    results = pulls.add_parser(
        "results", description="On the workstation, copy one head-visible result directory.",
        epilog="Example: cluster.py pull results benchmark-001 ~/archive/benchmark-001",
    )
    results.add_argument("source", metavar="HEAD_SOURCE", help="Name under results_root or absolute head path")
    results.add_argument("destination", metavar="LOCAL_DEST", nargs="?", type=Path, help="Default ./<source basename>")
    results.add_argument("--check", action="store_true", help=CHECK_HELP)
    sync = pulls.add_parser(
        "sync", description="On the workstation, copy missing directory names from the head's results_root.",
        epilog="Example: cluster.py pull sync --dest ~/archive",
    )
    sync.add_argument("--dest", dest="destination", type=Path, help="Default results/ under this checkout")
    sync.add_argument("--check", action="store_true", help=CHECK_HELP)

    actions = {
        "install": ("Install a full offline harness bundle", "BUNDLE_DIR"),
        "configure": ("Validate and apply inventory host settings", None),
        "register": ("Verify and register an installed legacy harness", "BASE_BUNDLE"),
        "patch": ("Apply a compatible source snapshot", "PATCH_DIR"),
        "start": ("Start Ray and verify profile membership", None),
        "restart": ("Restart Ray in dependency order", None),
        "stop": ("Stop selected Ray resources in dependency order", None),
        "status": ("Report installed release, host settings, Ray, and reachability", None),
    }
    for name, (summary, artifact) in actions.items():
        example = f"cluster.py {name}"
        if artifact:
            example += " /opt/shared/dgx-cluster/release-001"
        action = commands.add_parser(
            name, help=summary, description=f"On the management head, {summary[0].lower()}{summary[1:]}.",
            epilog=f"Example: {example} --nodes gx10-00 gx10-01",
        )
        if artifact:
            action.add_argument("artifact", metavar=artifact, type=Path, help="Verified artifact in shared storage")
        action.add_argument("--nodes", metavar="NODE", nargs="+", help="Unique node IDs (default all nodes in profile)")
        if name != "status":
            action.add_argument("--check", action="store_true", help=CHECK_HELP)
        else:
            action.set_defaults(check=True)
    return cli


def artifact_digest(path: Path) -> str:
    return hashlib.sha256((path / "SHA256SUMS").read_bytes()).hexdigest()


def build_command(options: Options, operation: Operation) -> None:
    from cluster_management.controller_build import build_controller, run_build

    output = options.output.expanduser().absolute() if options.output is not None else None
    if options.action == "controller" and output is not None:
        operation.record["artifact_identity"] = build_controller(ROOT, output)
        print(f"Controller release published at {output}")
        return
    if options.action == "bundle":
        arguments = ["bash", str(ROOT / "offline/build_bundle.sh")]
        if options.emulated:
            arguments.append("--emulated")
        if options.include_models:
            arguments.append("--include-models")
        if output is not None:
            arguments.append(str(output))
        else:
            output = ROOT / "offline/offline-bundle"
    elif options.action == "patch" and output is not None:
        reference = options.base.expanduser().absolute()
        arguments = [
            sys.executable, str(ROOT / "offline/cluster_release.py"), "build-patch", "--source", str(ROOT),
            "--base", str(reference), "--output", str(output),
        ]
        if options.include_client_deps:
            arguments.append("--include-client-deps")
    else:
        raise ValueError("A fresh output directory is required")
    run_build(arguments, ROOT)
    operation.record["artifact_identity"] = artifact_digest(output)


def transfer_command(options: Options, inventory: Inventory, operation: Operation) -> bool:
    from cluster_management.transfer import pull_results, pull_sync, push_artifact, stage_artifact

    endpoint = inventory.controller
    if options.command in {"push", "stage"}:
        source = Path(options.source).expanduser().absolute()
        if options.command == "push":
            report = push_artifact(
                source, endpoint.ssh_target, options.to if options.to is not None else endpoint.shared_root,
                options.disk.expanduser().absolute() if options.disk is not None else None, options.check,
            )
        else:
            report = stage_artifact(source, Path(endpoint.shared_root).expanduser(), options.check)
        operation.record["artifact_identity"] = report.identity
        print(f"{report.summary} (SHA256SUMS {report.identity})")
        return True
    destination = options.destination.expanduser().absolute() if options.destination is not None else None
    if options.action == "results":
        pull_results(options.source, destination, endpoint.ssh_target, endpoint.results_root, options.check)
        return True
    return pull_sync(destination if destination is not None else ROOT / "results", endpoint.ssh_target,
                     endpoint.results_root, options.check)


def run_release(
    options: Options, inventory: Inventory, selected: tuple[str, ...],
    operation: Operation, runner: AnsibleRunner,
) -> bool:
    from cluster_management.transfer import verify_artifact

    shared = Path(inventory.controller.shared_root).expanduser().resolve(strict=True)
    artifact = options.artifact.expanduser().resolve(strict=True)
    if artifact == shared or not artifact.is_relative_to(shared):
        raise ValueError(f"Use an artifact under shared_root ({shared})")
    backend = ROOT / "cluster-release.pyz"
    if not backend.is_file():
        raise OSError("The controller release backend is missing. Install a complete controller release.")
    identity = verify_artifact(artifact)
    operation.record.update(artifact_path=str(artifact), artifact_identity=identity)
    requests: dict[str, str] = {}
    for node_id in selected:
        node = inventory.nodes[node_id]
        payload = {
            "arguments": [
                options.command, "--source", node.source_dir, "--artifact", str(artifact), "--identity", identity,
                "--container", node.container,
            ],
            "environment": {key: node.env[key] for key in ("HF_CACHE",) if key in node.env},
        }
        requests[node_id] = base64.b64encode(json.dumps(payload).encode()).decode("ascii")
    variables: dict[str, object] = {
        "cluster_operation_targets": list(selected),
        "cluster_release_requests": requests,
        "cluster_release_backend": base64.b64encode(str(backend).encode()).decode("ascii"),
        "cluster_release_batch": len(selected),
        "cluster_release_readers": inventory.install_batch,
        "cluster_release_check": True,
    }
    print(f"Artifact {artifact} (SHA256SUMS {identity})")
    if not runner.run("release.yml", variables, expected_hosts=selected).ok:
        return False
    if options.check:
        return True
    batch = inventory.install_batch if options.command == "install" else 1
    return runner.run(
        "release.yml", variables | {"cluster_release_check": False, "cluster_release_batch": batch},
        expected_hosts=selected,
    ).ok


def run_nodes(
    options: Options, inventory: Inventory, profile: Profile, selected: tuple[str, ...], operation: Operation,
) -> bool:
    runner = AnsibleRunner(ROOT, inventory, profile, operation)
    try:
        if options.command in RELEASE_COMMANDS:
            return run_release(options, inventory, selected, operation, runner)
        from cluster_management.lifecycle import run_lifecycle

        return run_lifecycle(runner, inventory, profile, selected, options.command, options.check)
    finally:
        runner.summarize()


def main(arguments: list[str] | None = None) -> int:
    requested = sys.argv[1:] if arguments is None else arguments
    cli = parser()
    options = cli.parse_args(requested, namespace=Options())
    inventory = None
    selection = None
    try:
        if options.command != "build":
            inventory = load_inventory(options.config)
            if options.command in HEAD_COMMANDS:
                inventory.require_management_head()
                if options.command != "stage":
                    selection = inventory.select(options.profile, options.nodes)
    except InventoryError as error:
        cli.error(str(error))
    try:
        operation = Operation(requested, ROOT)
        if inventory is not None:
            operation.record["config_digest"] = inventory.digest
        if selection is not None:
            name, profile, selected = selection
            operation.record.update(profile=name, nodes=selected)
        operation.save()
    except (OSError, ValueError) as error:
        print(f"Cannot create operation log: {error}", file=sys.stderr)
        return 1
    exit_code = 1
    with operation.capture():
        try:
            mutates_head = options.command in HEAD_COMMANDS and not options.check
            with controller_lock() if mutates_head else nullcontext():
                if options.command == "build":
                    build_command(options, operation)
                    exit_code = 0
                elif inventory is not None and selection is not None:
                    exit_code = 0 if run_nodes(options, inventory, profile, selected, operation) else 1
                elif inventory is not None:
                    exit_code = 0 if transfer_command(options, inventory, operation) else 1
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"{options.command} failed: {error}", file=sys.stderr)
        except KeyboardInterrupt:
            print(f"{options.command} interrupted", file=sys.stderr)
        finally:
            operation.finish(exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
