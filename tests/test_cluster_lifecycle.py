from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest
from typing import cast
from unittest.mock import patch

from cluster_management.ansible.lifecycle_node import Request, execute
from cluster_management.ansible_runner import AnsibleRunner, Event, PlayResult
from cluster_management.inventory import Controller, Inventory, Node, Profile
from cluster_management.lifecycle import operate, run_lifecycle

ROOT = Path(__file__).resolve().parents[1]
HEAD = "spark-01"
WORKER = "spark-02"
HEAD_IP = "192.0.2.1"
WORKER_IP = "192.0.2.2"


class FixtureRunner:
    def __init__(self, *, unreachable_worker: bool = False, is_head_running: bool = True,
                 is_worker_attached: bool = True) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.memberships: list[list[str]] = []
        self.unreachable_worker = unreachable_worker
        self.is_head_running = is_head_running
        self.is_worker_attached = is_worker_attached

    def run(
        self, playbook: str, variables: dict[str, object], *, expected_hosts: tuple[str, ...],
    ) -> PlayResult:
        action = str(variables["cluster_lifecycle_action"])
        self.calls.append((action, expected_hosts))
        events: list[Event] = []
        requests = cast(dict[str, str], variables["cluster_lifecycle_requests"])
        for host in expected_hosts:
            request = json.loads(base64.b64decode(requests[host]))
            status = "ok"
            if action == "inspect":
                if host == WORKER and self.unreachable_worker:
                    status = "unreachable"
                is_stopped = host == HEAD and not self.is_head_running
                response = {
                    "id": "" if is_stopped else f"{host}-container", "state": "stopped" if is_stopped else "running",
                    "settings": "current", "topology_matches": True,
                    "members": ([HEAD_IP, *([WORKER_IP] if self.is_worker_attached else [])]
                                if host == HEAD and self.is_head_running else []),
                }
            elif action.endswith("-check"):
                response = {"runtime": {"ray_version": "pinned"}, "conforms": True}
            else:
                response = {}
            if action == "membership":
                self.memberships.append(request["expected_members"])
            self.assert_playbook(playbook)
            events.append({
                "host": host, "task": "Run node lifecycle action", "status": status,
                "stdout": json.dumps(response), "stderr": "", "phase": action, "rc": 0,
            })
            if status == "ok":
                events.append({
                    "host": host, "task": "Complete cluster phase", "status": "ok",
                    "stdout": "", "stderr": "", "phase": action, "rc": None,
                })
        return PlayResult(not any(event["status"] != "ok" for event in events), events, "", "")

    @staticmethod
    def assert_playbook(playbook: str) -> None:
        if playbook != "lifecycle.yml":
            raise AssertionError(f"unexpected playbook {playbook}")


class LifecyclePlanningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.profile = Profile(HEAD, (HEAD, WORKER), 9500)
        self.inventory = Inventory(
            Controller("management", "management", "/shared", "/results"),
            {
                "management": Node("management", None, "192.0.2.3", "/source", "/usr/bin/python3", "ray", {}),
                HEAD: Node(HEAD, HEAD, HEAD_IP, "/source", "/usr/bin/python3", "ray", {}),
                WORKER: Node(WORKER, WORKER, WORKER_IP, "/source", "/usr/bin/python3", "ray", {}),
            },
            {"pair": self.profile}, "pair", 2, 1, "fixture",
        )

    def run_command(
        self, runner: FixtureRunner, command: str, nodes: tuple[str, ...], *, check: bool = False,
    ) -> bool:
        return run_lifecycle(cast(AnsibleRunner, runner), self.inventory, self.profile, nodes, command, check)

    def test_worker_restart_leaves_alternate_head_running(self) -> None:
        runner = FixtureRunner()
        self.assertTrue(self.run_command(runner, "restart", (WORKER,)))
        self.assertEqual(runner.calls, [
            ("inspect", (HEAD, WORKER)), ("restart-check", (WORKER,)), ("start-check", (HEAD,)),
            ("stop", (WORKER,)), ("membership", (HEAD,)), ("start", (WORKER,)), ("membership", (HEAD,)),
        ])
        self.assertEqual(runner.memberships, [[HEAD_IP], [HEAD_IP, WORKER_IP]])

    def test_worker_deploy_checks_for_running_head_before_stopping(self) -> None:
        runner = FixtureRunner(is_head_running=False)
        with self.assertRaisesRegex(ValueError, "require a compatible running Ray head"):
            operate(cast(AnsibleRunner, runner), self.inventory, self.profile, (WORKER,), "stop", False,
                    requires_running_head=True)
        self.assertEqual(runner.calls, [("inspect", (HEAD, WORKER))])

    def test_head_only_restart_refuses_attached_unselected_worker(self) -> None:
        runner = FixtureRunner()
        self.assertFalse(self.run_command(runner, "restart", (HEAD,)))
        self.assertEqual(runner.calls, [("inspect", (HEAD,))])

    def test_conforming_start_is_read_only(self) -> None:
        runner = FixtureRunner()
        self.assertTrue(self.run_command(runner, "start", self.profile.nodes))
        self.assertEqual(runner.calls, [
            ("inspect", (HEAD, WORKER)), ("start-check", (HEAD, WORKER)), ("membership", (HEAD,)),
        ])

    def test_start_check_stops_after_preflight(self) -> None:
        runner = FixtureRunner()
        self.assertTrue(self.run_command(runner, "start", self.profile.nodes, check=True))
        self.assertEqual(runner.calls, [("inspect", (HEAD, WORKER)), ("start-check", (HEAD, WORKER))])

    def test_status_with_unreachable_worker_returns_failure(self) -> None:
        runner = FixtureRunner(unreachable_worker=True)
        self.assertFalse(self.run_command(runner, "status", (WORKER,)))
        self.assertEqual(runner.calls, [("inspect", (HEAD, WORKER))])

    def test_removed_unreachable_worker_must_be_absent_from_live_membership(self) -> None:
        for attached in (True, False):
            runner = FixtureRunner(unreachable_worker=True, is_worker_attached=attached)
            arguments = (cast(AnsibleRunner, runner), self.inventory, self.profile, self.profile.nodes, "stop", False)
            if attached:
                with self.assertRaisesRegex(ValueError, "still attached"):
                    operate(*arguments, removable_nodes=frozenset({WORKER}))
            else:
                self.assertTrue(operate(*arguments, removable_nodes=frozenset({WORKER})))
                self.assertEqual(runner.calls, [
                    ("inspect", (HEAD, WORKER)), ("stop-check", (HEAD,)), ("stop", (HEAD,)),
                ])


class ManagedSettingsTests(unittest.TestCase):
    def test_managed_preview_apply_and_export_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scripts = root / "scripts"
            scripts.mkdir()
            for name in ("load_env.sh", "connectx_env.sh", "runtime_defaults.sh", "resource_manager.py"):
                shutil.copy2(ROOT / "scripts" / name, scripts / name)
            commands = root / "bin"
            commands.mkdir()
            process_root = root / "proc"
            process_root.mkdir()
            for name, body in {
                "docker": '[[ "$1" == ps ]]',
                "ip": "printf '%s\\n' '2: cx0 inet 192.0.2.1/24 scope global cx0'",
            }.items():
                executable = commands / name
                executable.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
                executable.chmod(0o700)
            local = root / ".env"
            local.write_text("NCCL_NET_PLUGIN=local\n", encoding="utf-8")
            runtime = root / ".offline-runtime.env"
            runtime.write_text("NCCL_NET_PLUGIN=installed\n", encoding="utf-8")
            managed = root / ".env.cluster"
            injected = root / "unexpected"
            literal = f"site '$(touch {injected}) $HOME"
            settings = {
                "source_dir": str(root), "hostname": socket.gethostname().partition(".")[0],
                "ray_ip": HEAD_IP, "ray_port": 9500, "head_ip": HEAD_IP, "role": "head",
                "container_name": "ray", "environment": {
                    "NCCL_IB_DISABLE": "1", "NCCL_NET_PLUGIN": literal,
                    "NCCL_SOCKET_IFNAME": "=cx0", "HF_CACHE": f"{root}/cache",
                },
            }
            environment = {
                "PATH": f"{commands}:{os.environ['PATH']}", "HOME": str(root),
                "RESOURCE_PROC_ROOT": str(process_root), "CAMPAIGN_LOCK_FILE": str(root / "lock"),
            }
            with patch.dict(os.environ, environment, clear=True):
                preview = execute(Request(action="configure-check", **settings))
                self.assertEqual(preview["settings"], "drift")
                self.assertFalse(managed.exists())
                self.assertFalse((root / "lock").exists())
                self.assertFalse((root / "cache").exists())
                self.assertEqual(execute(Request(action="configure", **settings))["settings"], "drift")
                self.assertEqual(execute(Request(action="configure", **settings))["settings"], "current")
                arguments = ["bash", "-c", 'source "$1"; printf "%s" "$NCCL_NET_PLUGIN"', "loader",
                             str(scripts / "load_env.sh")]
                self.assertEqual(subprocess.check_output(arguments, text=True), literal)
                with patch.dict(os.environ, {"NCCL_NET_PLUGIN": "caller"}):
                    self.assertEqual(subprocess.check_output(arguments, text=True), "caller")
                self.assertFalse(injected.exists())
            self.assertEqual(local.read_text(encoding="utf-8"), "NCCL_NET_PLUGIN=local\n")
            self.assertEqual(runtime.read_text(encoding="utf-8"), "NCCL_NET_PLUGIN=installed\n")


if __name__ == "__main__":
    unittest.main()
