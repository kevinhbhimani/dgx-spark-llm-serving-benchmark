#!/usr/bin/env python3
"""Manage the offline DGX Spark cluster and its artifact transfers."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

from cluster_management.ansible_runner import AnsibleRunner
from cluster_management.inventory import DEFAULT_CONFIG, Inventory, InventoryError, Profile, load_inventory
from cluster_management.operation import Operation, controller_lock
from cluster_management.transfer import ARTIFACT_SLOTS

ROOT = Path(__file__).resolve().parent
LOCAL_DEPLOY_ROOT = Path("offline/cluster-deploys")
RELEASE_COMMANDS = frozenset({"install", "register", "patch"})
HEAD_COMMANDS = RELEASE_COMMANDS | {"stage", "deploy", "configure", "start", "restart", "stop", "status"}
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
    bundle_output: Path | None
    base: Path | None
    emulated: bool
    include_models: bool
    include_client_deps: bool
    to: str | None
    disk: Path | None
    destination: Path | None
    head_config: str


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
    bundle_destinations = bundle.add_mutually_exclusive_group()
    bundle_destinations.add_argument("bundle_output", metavar="OUTPUT_DIR", type=Path, nargs="?",
                                     help="Default offline/cluster-deploys/bundle")
    bundle_destinations.add_argument("--output", type=Path, help="Replace the selected local bundle directory")
    patch = builds.add_parser(
        "patch", description="On the workstation, build a source snapshot compatible with the deployed runtime.",
        epilog="Example: cluster.py build patch --base ~/artifacts/bundle-001 --output ~/artifacts/harness-002",
    )
    patch.add_argument("--base", type=Path, help="Reference bundle, snapshot, or exported deployment receipt (default query head)")
    patch.add_argument("--output", type=Path, help="Default offline/cluster-deploys/source-patch")
    patch.add_argument("--include-client-deps", action="store_true", help="Bundle a replacement client wheelhouse")
    config_patch = builds.add_parser("config", help="Build a config-only patch from configs/ and the selected TOML inventory")
    config_patch.add_argument("--output", type=Path, help="Default offline/cluster-deploys/config-patch")

    compare = commands.add_parser("compare", help="Compare the local checkout to the selected Ray head's registered release")
    compare.add_argument("--output", type=Path, help="Export the receipt for an offline patch build")
    compare.add_argument("--head-config", default=str(DEFAULT_CONFIG), help="Inventory path on the management head")

    push = commands.add_parser("push", help="Publish artifacts from the workstation")
    push_artifact = push.add_subparsers(dest="action", required=True).add_parser(
        "artifact", description="On the workstation, publish an artifact to the head or mounted disk.",
        epilog="Example: cluster.py push artifact ~/artifacts/bundle-001 --disk /media/transfer",
    )
    push_artifact.add_argument("source", metavar="SOURCE",
                               help="Local artifact directory or bundle, source-patch, or config-patch")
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
        "deploy": ("Deploy bundle, source-patch, or config-patch and verify Ray membership", "ARTIFACT"),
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
        if name == "deploy":
            example += " bundle"
        elif artifact:
            example += " /opt/shared/llm-benchmarking/bundle"
        action = commands.add_parser(
            name, help=summary, description=f"On the management head, {summary[0].lower()}{summary[1:]}.",
            epilog=f"Example: {example} --nodes gx10-00 gx10-01",
        )
        if artifact:
            artifact_help = "Name under shared_root or path to a shared artifact" if name == "deploy" else (
                "Verified artifact in shared storage"
            )
            action.add_argument("artifact", metavar=artifact, type=Path, help=artifact_help)
        action.add_argument("--nodes", metavar="NODE", nargs="+", help="Unique node IDs (default all nodes in profile)")
        if name != "status":
            check_help = "Verify the shared artifact and preview the Ray stop without applying the release" if (
                name == "deploy"
            ) else CHECK_HELP
            action.add_argument("--check", action="store_true", help=check_help)
        else:
            action.set_defaults(check=True)
    return cli


def fetch_receipt(inventory: Inventory, profile_name: str | None, head_config: str = str(DEFAULT_CONFIG)) -> dict[str, object]:
    from cluster_management.transfer import deployed_receipt

    _, profile, _ = inventory.select(profile_name, None)
    head = inventory.nodes[profile.head]
    relay = head.ssh_target if profile.head != inventory.controller.node else None
    print(f"Querying registered release on Ray head {profile.head}")
    return deployed_receipt(inventory.controller.ssh_target, head.source_dir, head_config, ray_head_target=relay)


def compare_command(options: Options, inventory: Inventory, operation: Operation) -> None:
    from offline import cluster_release, source_release

    receipt = fetch_receipt(inventory, options.profile, options.head_config)
    with tempfile.TemporaryDirectory(prefix="cluster-compare-") as temporary:
        path = Path(temporary) / "receipt.json"
        source_release.write_json(path, receipt)
        deployed = source_release.Release.read(path)
    runtime = cluster_release.Runtime.parse(receipt.get("cluster_runtime"))
    local = source_release.inventory(ROOT)
    recorded = tuple(entry for entry in deployed.files if entry.path != source_release.SOURCE_METADATA)
    source_release.report_changes(recorded, local)
    remote_drift = receipt.get("observed_source_drift")
    if isinstance(remote_drift, list) and remote_drift:
        print("Managed files with deployed drift: " + ", ".join(str(name) for name in remote_drift))
    remote_config = receipt.get("observed_config_sha256")
    print(f"Head inventory {remote_config or 'unknown'}; local inventory {inventory.digest}")
    if remote_config != inventory.digest:
        print("Cluster inventory differs or is unavailable on the management head")
    print(f"Deployed source {deployed.source_sha256}; Ray {runtime.ray_version}; "
          f"image {runtime.image_fingerprint or runtime.image_config_digest}; "
          f"client lock {runtime.client_lock_sha256}")
    runtime_changes = [name for name, checksum in runtime.image_inputs.items()
                       if not (ROOT / name).is_file() or source_release.sha256_file(ROOT / name) != checksum]
    if runtime_changes:
        print("Full bundle required for changed image inputs: " + ", ".join(runtime_changes))
    elif not (ROOT / cluster_release.LOCK_NAME).is_file() or source_release.sha256_file(
        ROOT / cluster_release.LOCK_NAME
    ) != runtime.client_lock_sha256:
        print("Client dependency update required")
    else:
        print("Source and config patches are compatible with the recorded runtime")
    operation.record["deployed_source_sha256"] = deployed.source_sha256
    if options.output is not None:
        output = options.output.expanduser().absolute()
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as handle:
            json.dump(receipt, handle, indent=2, sort_keys=True)
            handle.write("\n")
        print(f"Exported deployment receipt to {output}")


def build_command(options: Options, operation: Operation, inventory: Inventory | None = None) -> None:
    from cluster_management.controller_build import build_controller, run_build
    from cluster_management.transfer import check_build_destination, publish_local_build

    if options.action == "controller":
        if options.output is None:
            raise ValueError("A controller output directory is required")
        output = options.output.expanduser().absolute()
        operation.record["artifact_identity"] = build_controller(ROOT, output)
        print(f"Controller release published at {output}")
        return
    requested_output = options.output
    if options.action == "bundle" and options.bundle_output is not None:
        requested_output = options.bundle_output
    default_root = (ROOT / LOCAL_DEPLOY_ROOT).resolve()
    output = (requested_output or default_root / ARTIFACT_SLOTS[options.action]).expanduser().absolute()
    output = output.parent.resolve() / output.name
    reserved = output.parent == default_root and output.name in ARTIFACT_SLOTS.values()
    check_build_destination(output, reserved=reserved)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".offline-cluster-build-", dir=output.parent) as temporary:
        staged = Path(temporary) / "artifact"
        if options.action == "bundle":
            arguments = ["bash", str(ROOT / "offline/build_bundle.sh")]
            if options.emulated:
                arguments.append("--emulated")
            if options.include_models:
                arguments.append("--include-models")
            if inventory is not None:
                arguments.extend(("--inventory", str(options.config.expanduser().absolute())))
            arguments.append(str(staged))
        elif options.action == "config":
            arguments = [sys.executable, str(ROOT / "offline/cluster_release.py"), "build-config",
                         "--source", str(ROOT), "--inventory", str(options.config.expanduser().absolute()),
                         "--output", str(staged)]
        else:
            if options.base is not None:
                reference = options.base.expanduser().absolute()
            elif inventory is not None:
                reference = Path(temporary) / "receipt.json"
                reference.write_text(json.dumps(fetch_receipt(inventory, options.profile)), encoding="utf-8")
            else:
                raise ValueError("A reference or management head inventory is required")
            arguments = [
                sys.executable, str(ROOT / "offline/cluster_release.py"), "build-patch", "--source", str(ROOT),
                "--base", str(reference), "--output", str(staged),
            ]
            if options.include_client_deps:
                arguments.append("--include-client-deps")
            if inventory is not None:
                arguments.extend(("--inventory", str(options.config.expanduser().absolute())))
        run_build(arguments, ROOT)
        operation.record["artifact_identity"] = publish_local_build(staged, output, options.action, reserved=reserved)
    operation.record["artifact_path"] = str(output)
    print(f"Artifact published at {output}")


def transfer_command(options: Options, inventory: Inventory, operation: Operation) -> bool:
    from cluster_management.transfer import pull_results, pull_sync, push_artifact, stage_artifact

    endpoint = inventory.controller
    if options.command in {"push", "stage"}:
        source = (ROOT / LOCAL_DEPLOY_ROOT / options.source if options.command == "push"
                  and options.source in ARTIFACT_SLOTS.values() else Path(options.source).expanduser().absolute())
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


def run_nodes(
    options: Options, inventory: Inventory, profile_name: str, profile: Profile, selected: tuple[str, ...],
    operation: Operation,
) -> bool:
    if options.command == "deploy":
        from cluster_management.deploy import run_deploy

        return run_deploy(
            ROOT, inventory, profile, selected, operation, config=options.config, profile_name=profile_name,
            artifact=options.artifact, is_check=options.check,
            requested_profile=options.profile,
        )
    runner = AnsibleRunner(ROOT, inventory, profile, operation)
    try:
        if options.command in RELEASE_COMMANDS:
            from cluster_management.release import prepare_release

            release = prepare_release(
                ROOT, inventory, selected, options.artifact, operation, requested_command=options.command,
            )
            return release.run_phase(runner, is_check=True) and (
                options.check or release.run_phase(runner, is_check=False)
            )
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
        if options.command != "build" or options.action == "config" or (
            options.action == "patch" and options.base is None
        ) or (options.action in {"bundle", "patch"} and (
            options.config != DEFAULT_CONFIG or options.config.expanduser().is_file()
        )):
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
            profile_name, _, selected = selection
            operation.record.update(profile=profile_name, nodes=selected)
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
                    build_command(options, operation, inventory)
                    exit_code = 0
                elif options.command == "compare" and inventory is not None:
                    compare_command(options, inventory, operation)
                    exit_code = 0
                elif inventory is not None and selection is not None:
                    from cluster_management.transfer import _destination_lock

                    release_apply = options.command in RELEASE_COMMANDS | {"deploy"} and not options.check
                    with _destination_lock(Path(inventory.controller.shared_root).expanduser().resolve()) if release_apply else nullcontext():
                        exit_code = 0 if run_nodes(options, inventory, *selection, operation) else 1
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
