"""Plan Ray and host settings operations and execute each phase through Ansible."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from .ansible_runner import AnsibleRunner
from .inventory import Inventory, Profile

NODE_BACKEND = Path(__file__).resolve().parent / "ansible/lifecycle_node.py"
PLAYBOOK_NAME = "lifecycle.yml"
ACTION_TASK = "Run node lifecycle action"
MEMBERSHIP_ATTEMPTS = 20
MUTATING_ACTIONS = {"configure", "start", "stop"}


def ordered_targets(profile: Profile, nodes: set[str]) -> tuple[str, ...]:
    return tuple(node_id for node_id in profile.nodes if node_id in nodes)


def phase(
    runner: AnsibleRunner, inventory: Inventory, profile: Profile, action: str,
    targets: tuple[str, ...], *, container_ids: dict[str, object] | None = None,
    allowed_members: set[str] | None = None, expected_members: set[str] | None = None,
    allow_partial: bool = False,
) -> dict[str, dict[str, object]]:
    if not targets:
        return {}
    print(f"[cluster] {action}: {', '.join(targets)}", flush=True)
    requests: dict[str, str] = {}
    for node_id in targets:
        node = inventory.nodes[node_id]
        request = {
            "action": action, "source_dir": node.source_dir, "hostname": node.hostname,
            "environment": node.env, "ray_ip": node.ray_ip, "ray_port": profile.ray_port,
            "head_ip": inventory.nodes[profile.head].ray_ip, "role": "head" if node_id == profile.head else "worker",
            "container_name": node.container, "expected_container_id": (container_ids or {}).get(node_id, ""),
            "allowed_members": sorted(allowed_members or ()), "expected_members": sorted(expected_members or ()),
        }
        requests[node_id] = base64.b64encode(json.dumps(request).encode()).decode("ascii")
    result = runner.run(PLAYBOOK_NAME, {
        "cluster_operation_targets": list(targets),
        "cluster_lifecycle_backend": base64.b64encode(NODE_BACKEND.read_bytes()).decode("ascii"),
        "cluster_lifecycle_requests": requests,
        "cluster_lifecycle_action": action,
        "cluster_lifecycle_mutating": action in MUTATING_ACTIONS,
        "cluster_lifecycle_attempts": MEMBERSHIP_ATTEMPTS if action == "membership" else 1,
    }, expected_hosts=targets)
    if not result.ok and not allow_partial:
        raise ValueError(f"{action} failed on the selected hosts. See the node operation logs.")
    completed = set(targets) if result.ok else {
        event["host"] for event in result.events
        if event["task"] == "Complete cluster phase" and event["status"] == "ok"
    }
    results: dict[str, dict[str, object]] = {}
    for event in result.events:
        if event["task"] != ACTION_TASK or event["status"] != "ok" or event["host"] not in completed:
            continue
        try:
            response = json.loads(event["stdout"])
        except ValueError as error:
            raise ValueError(f"{event['host']} returned an invalid result for {action}") from error
        if not isinstance(response, dict):
            raise ValueError(f"{event['host']} returned an invalid result for {action}")
        results[event["host"]] = response
    missing = set(targets) - results.keys()
    if missing and not allow_partial:
        raise ValueError(f"{action} returned no results for {', '.join(sorted(missing))}")
    if not result.ok:
        if not missing:
            raise ValueError(f"{action} reported an Ansible failure. See the node operation logs.")
        for node_id in targets:
            if node_id in missing:
                unreachable = any(event["host"] == node_id and event["status"] == "unreachable"
                                  for event in result.events)
                print(f"{node_id}: {'unreachable' if unreachable else 'probe unresolved'}")
    return results


def show_status(
    snapshots: dict[str, dict[str, object]], inventory: Inventory, profile: Profile,
) -> bool:
    is_resolved = True
    profile_addresses = {inventory.nodes[node_id].ray_ip for node_id in profile.nodes}
    for node_id in ordered_targets(profile, set(snapshots)):
        snapshot = snapshots[node_id]
        state = snapshot["state"]
        if snapshot.get("topology_matches") is False:
            state = f"{state}, topology mismatch"
        print(f"{node_id}: reachable, Ray {state}, settings {snapshot['settings']}, "
              f"source {snapshot.get('source') or 'unknown'}")
        runtime = snapshot.get("installed_runtime")
        if isinstance(runtime, dict):
            print(f"  installed Ray {runtime.get('ray_version')}, image "
                  f"{runtime.get('image_fingerprint') or runtime.get('image_config_digest')}, "
                  f"client lock {runtime.get('client_lock_sha256')}")
        if snapshot.get("id"):
            print(f"  container role {snapshot.get('role') or 'unknown'}, "
                  f"endpoint {snapshot.get('endpoint') or 'unknown'}, image {snapshot.get('image') or 'unknown'}")
        if node_id == profile.head:
            live = observed_members(snapshot)
            if live:
                print(f"  membership {', '.join(sorted(live))}")
                outside = live - profile_addresses
                if outside:
                    is_resolved = False
                    print(f"  unexpected members {', '.join(sorted(outside))}")
            if snapshot.get("membership_error") or (snapshot["state"] == "running" and not live):
                is_resolved = False
                print(f"  membership unresolved: {snapshot.get('membership_error') or 'head topology mismatch'}")
    return is_resolved


def observed_members(snapshot: dict[str, object]) -> set[str]:
    members = snapshot.get("members")
    if not isinstance(members, list) or any(not isinstance(address, str) for address in members):
        raise ValueError("Ray head returned an invalid membership response")
    return set(members)


def run_lifecycle(
    runner: AnsibleRunner, inventory: Inventory, profile: Profile,
    selected: tuple[str, ...], command: str, check: bool,
) -> bool:
    try:
        return operate(runner, inventory, profile, selected, command, check)
    except ValueError as error:
        print(f"[cluster] {error}")
        return False


def operate(
    runner: AnsibleRunner, inventory: Inventory, profile: Profile,
    selected: tuple[str, ...], command: str, check: bool, *, requires_running_head: bool = False,
    removable_nodes: frozenset[str] = frozenset(),
) -> bool:
    selection = set(selected)
    if command == "configure":
        action = "configure-check" if check else "configure-preflight"
        plan = phase(runner, inventory, profile, action, selected)
        changed = tuple(node_id for node_id in selected if plan[node_id]["settings"] == "drift")
        for node_id in selected:
            print(f"{node_id}: {'managed settings differ' if node_id in changed else 'managed settings current'}")
        if changed and not check:
            phase(runner, inventory, profile, "configure", changed)
        return True

    head = profile.head
    head_address = inventory.nodes[head].ray_ip
    needs_head = requires_running_head or command in {"start", "restart"}
    inspect_targets = selection | ({head} if needs_head or command == "status" else set())
    snapshots = phase(runner, inventory, profile, "inspect", ordered_targets(profile, inspect_targets),
                      allow_partial=command == "status" or (command == "stop" and bool(removable_nodes)))
    if command == "status":
        return show_status(snapshots, inventory, profile) and set(snapshots) == inspect_targets

    if head in snapshots and snapshots[head].get("membership_error"):
        raise ValueError(f"{head}: {snapshots[head]['membership_error']}")
    live_before = observed_members(snapshots[head]) if head in snapshots else set()
    missing = inspect_targets - snapshots.keys()
    if missing:
        if command != "stop" or head not in snapshots or missing - removable_nodes:
            raise ValueError(f"required hosts could not be inspected: {', '.join(sorted(missing))}")
        if snapshots[head]["state"] == "running" and not live_before:
            raise ValueError("previous head membership is unresolved")
        if live_before & {inventory.nodes[node_id].ray_ip for node_id in missing}:
            raise ValueError("an unreachable removed node is still attached to the previous Ray head")
        print(f"[cluster] Removed nodes absent from previous Ray membership: {', '.join(sorted(missing))}")
        selection -= missing
        selected = ordered_targets(profile, selection)
    selected_addresses = {inventory.nodes[node_id].ray_ip for node_id in selected}
    profile_addresses = {inventory.nodes[node_id].ray_ip: node_id for node_id in profile.nodes}
    unexpected = live_before - profile_addresses.keys()
    if unexpected:
        raise ValueError(f"unexpected live Ray members: {', '.join(sorted(unexpected))}")
    if command in {"stop", "restart"} and head in selection:
        unselected = live_before - selected_addresses
        if unselected:
            raise ValueError(f"head has attached workers outside the selection: {', '.join(sorted(unselected))}")
    if needs_head and head not in selection and head_address not in live_before:
        raise ValueError(f"{head}: worker operations require a compatible running Ray head")

    container_ids = {node_id: snapshots[node_id]["id"] for node_id in selected}
    workers = tuple(node_id for node_id in selected if node_id != head)
    head_target = (head,) if head in selection else ()
    live_peers = {profile_addresses[address] for address in live_before} - selection
    if command == "stop":
        phase(runner, inventory, profile, "stop-check", selected, allowed_members=selected_addresses)
        start_plan: dict[str, dict[str, object]] = {}
    else:
        start_plan = phase(runner, inventory, profile, f"{command}-check", selected,
                           allowed_members=selected_addresses)
        start_plan.update(phase(runner, inventory, profile, "start-check", ordered_targets(profile, live_peers)))
        baseline = start_plan[selected[0]]["runtime"]
        for node_id in ordered_targets(profile, set(start_plan)):
            if start_plan[node_id]["runtime"] != baseline:
                raise ValueError(f"{node_id}: installed runtime is incompatible with {selected[0]}")
            if node_id in live_peers and start_plan[node_id].get("conforms") is not True:
                raise ValueError(f"{node_id}: attached peer has no conforming Ray container")
            if command == "start" and start_plan[node_id].get("conforms") is True:
                if inventory.nodes[node_id].ray_ip not in live_before:
                    raise ValueError(f"{node_id}: container is running outside the observed membership, run restart")

    if check:
        if command == "start":
            pending = tuple(node_id for node_id in selected if start_plan[node_id]["conforms"] is not True)
            print(f"Would start {', '.join(pending) if pending else 'no nodes'}")
        elif command == "stop":
            running = tuple(node_id for node_id in selected if snapshots[node_id]["state"] == "running")
            print(f"Would stop {', '.join(running) if running else 'no nodes'}")
        else:
            print(f"Would {command} {', '.join(selected)}")
        return True

    if command in {"stop", "restart"}:
        for targets in (workers, head_target):
            present = tuple(node_id for node_id in targets if snapshots[node_id]["state"] == "running")
            phase(runner, inventory, profile, "stop", present, container_ids=container_ids,
                  allowed_members=selected_addresses)
        if command == "stop":
            return True
        container_ids = {node_id: container_ids[node_id] for node_id in selected
                         if snapshots[node_id]["state"] != "running"}
        before_workers = {head_address} if head_target else live_before - selected_addresses
    else:
        workers = tuple(node_id for node_id in workers if start_plan[node_id]["conforms"] is not True)
        head_target = tuple(node_id for node_id in head_target if start_plan[node_id]["conforms"] is not True)
        before_workers = live_before | {head_address}

    phase(runner, inventory, profile, "start", head_target, container_ids=container_ids)
    if workers:
        phase(runner, inventory, profile, "membership", (head,), expected_members=before_workers)
        phase(runner, inventory, profile, "start", workers, container_ids=container_ids)
    phase(runner, inventory, profile, "membership", (head,), expected_members=live_before | selected_addresses)
    return True
