"""Invoke the bundled Ansible controller and record per-node outcomes."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from .inventory import Inventory, Profile
from .operation import Operation

COMPLETE_TASK = "Complete cluster phase"
TERMINAL_FAILURES = {"unreachable", "failed"}


class Event(TypedDict):
    host: str
    task: str
    status: str
    stdout: str
    stderr: str
    rc: int | None
    phase: str


@dataclass(frozen=True)
class PlayResult:
    ok: bool
    events: list[Event]
    stdout: str
    stderr: str


class AnsibleRunner:
    def __init__(self, root: Path, inventory: Inventory, profile: Profile, operation: Operation,
                 *, phase_namespace: str = "") -> None:
        self.root = root
        self.profile = profile
        self.operation = operation
        self.forks = inventory.forks
        self.playbooks = root / "cluster_management/ansible"
        self.executable = root / ".venv/bin/ansible-playbook"
        if not self.executable.is_file():
            raise OSError("Bundled ansible-playbook is missing. Install the offline controller release.")
        self.environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith("ANSIBLE_") and key not in {"PYTHONPATH", "PYTHONHOME"}
        } | {
            "ANSIBLE_CONFIG": str(self.playbooks / "ansible.cfg"),
            "ANSIBLE_CALLBACK_PLUGINS": str(self.playbooks / "callback_plugins"),
            "ANSIBLE_CALLBACKS_ENABLED": "cluster_events",
            "ANSIBLE_NOCOLOR": "1",
        }
        version = subprocess.run(
            [str(self.executable), "--version"], env=self.environment, cwd=self.playbooks,
            text=True, capture_output=True, check=True,
        ).stdout.splitlines()
        metadata = root / "controller-release.json"
        if metadata.is_file():
            pinned = json.loads(metadata.read_text(encoding="utf-8"))["ansible_core"]
            if not version or f"[core {pinned}]" not in version[0]:
                raise OSError(f"Bundled Ansible must match the release pin {pinned!r}")
        self.operation.record["ansible_version"] = version[0] if version else "unknown"
        self.directory = operation.directory
        self.phase_prefix = f"{phase_namespace}-" if phase_namespace else ""
        self.inventory_path = self.directory / f"{self.phase_prefix}inventory.json"
        self.inventory_path.write_text(json.dumps(inventory.ansible_inventory(profile)), encoding="utf-8")
        self.events: list[Event] = []
        self.outcomes: dict[str, dict[str, str]] = {}
        self.phase_count = 0

    def run(
        self, playbook: str, variables: dict[str, object], *, expected_hosts: tuple[str, ...],
    ) -> PlayResult:
        if not re.fullmatch(r"[a-z][a-z0-9_-]*\.ya?ml", playbook):
            raise ValueError(f"Invalid bundled playbook {playbook!r}")
        if not expected_hosts or set(expected_hosts).difference(self.profile.nodes):
            raise ValueError("The playbook must select nodes in the active profile")
        self.phase_count += 1
        phase = f"{self.phase_prefix}{self.phase_count:02d}-{Path(playbook).stem}"
        arguments = self.directory / f"{phase}.json"
        event_file = self.directory / f"{phase}.jsonl"
        stdout_file = self.directory / f"{phase}.stdout"
        stderr_file = self.directory / f"{phase}.stderr"
        arguments.write_text(json.dumps(variables), encoding="utf-8")
        print(f"{phase} on {', '.join(expected_hosts)}", flush=True)
        with stdout_file.open("w", encoding="utf-8") as stdout, stderr_file.open("w", encoding="utf-8") as stderr:
            process = subprocess.run(
                [
                    str(self.executable), "--inventory", str(self.inventory_path),
                    "--forks", str(self.forks), "--extra-vars", f"@{arguments}", str(self.playbooks / playbook),
                ],
                cwd=self.playbooks, env=self.environment | {
                    "DGX_CLUSTER_EVENT_FILE": str(event_file), "DGX_CLUSTER_PHASE": phase,
                },
                stdout=stdout, stderr=stderr, check=False,
            )
        events: list[Event] = []
        if event_file.is_file():
            with event_file.open(encoding="utf-8") as stream:
                events = [json.loads(line) for line in stream]
        self.events.extend(events)
        outcomes = dict.fromkeys(expected_hosts, "incomplete")
        for event in events:
            host = event["host"]
            if host not in outcomes:
                continue
            if event["status"] in TERMINAL_FAILURES:
                outcomes[host] = event["status"]
            elif event["task"] == COMPLETE_TASK and outcomes[host] == "incomplete":
                if event["status"] in {"ok", "skipped"}:
                    outcomes[host] = event["status"]
        self.outcomes[phase] = outcomes
        recorded = self.operation.record.get("node_phases", {})
        if not isinstance(recorded, dict):
            raise ValueError("Invalid node phase record")
        self.operation.record["node_phases"] = recorded | self.outcomes
        self.operation.save()
        success = process.returncode == 0 and all(value in {"ok", "skipped"} for value in outcomes.values())
        if not success:
            print(f"{phase} failed or was incomplete. Ansible diagnostics at {stdout_file} and {stderr_file}")
        return PlayResult(
            success, events, stdout_file.read_text(encoding="utf-8"), stderr_file.read_text(encoding="utf-8"),
        )

    def summarize(self, *, include_success_output: bool = True) -> None:
        for host in self.profile.nodes:
            events = [event for event in self.events if event["host"] == host]
            phases = {phase: outcomes[host] for phase, outcomes in self.outcomes.items() if host in outcomes}
            if not events and not phases:
                continue
            log = self.directory / f"node-{self.phase_prefix}{host}.log"
            with log.open("w", encoding="utf-8") as stream:
                for event in events:
                    print(f'{event["phase"]} {event["task"]} [{event["status"]}, rc={event["rc"]}]', file=stream)
                    for field in ("stdout", "stderr"):
                        if event[field]:
                            print(f'{field}: {event[field]}', file=stream)
            results = ", ".join(f"{phase} {outcome}" for phase, outcome in phases.items())
            print(f"[{host}] {results}. {log}")
            for event in events:
                if not include_success_output and event["status"] not in TERMINAL_FAILURES:
                    continue
                if event["stdout"] or (event["stderr"] and event["status"] != "retry"):
                    print(event["stdout"] or event["stderr"])
                    if event["stdout"] and event["stderr"]:
                        print(event["stderr"])
