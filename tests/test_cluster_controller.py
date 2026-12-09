from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cluster_management.ansible_runner import AnsibleRunner
from cluster_management.inventory import InventoryError, load_inventory
from cluster_management.operation import Operation

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "cluster_management/cluster.example.toml"


class InventoryTests(unittest.TestCase):
    def test_sample_routes_management_head_locally(self) -> None:
        inventory = load_inventory(SAMPLE)
        _, profile, selected = inventory.select(None, ["gx10-03", "gx10-00"])
        self.assertEqual(selected, ("gx10-00", "gx10-03"))
        generated = inventory.ansible_inventory(profile)
        hosts = generated["cluster_nodes"]["hosts"]
        self.assertEqual(hosts["gx10-00"]["ansible_connection"], "local")
        self.assertTrue(all(hosts[node]["ansible_connection"] == "ssh" for node in profile.nodes[1:]))
        _, alternate, selected = inventory.select("pair", None)
        self.assertEqual(alternate.head, "gx10-01")
        self.assertEqual(selected, ("gx10-01", "gx10-02"))
        self.assertNotIn("gx10-00", inventory.ansible_inventory(alternate)["cluster_nodes"]["hosts"])

    def test_undefined_selection_and_duplicate_nodes_fail(self) -> None:
        inventory = load_inventory(SAMPLE)
        with self.assertRaisesRegex(InventoryError, "duplicate"):
            inventory.select("all", ["gx10-00", "gx10-00"])
        with self.assertRaisesRegex(InventoryError, "outside profile"):
            inventory.select("pair", ["gx10-00"])

    def test_invalid_inventory_fails_before_host_access(self) -> None:
        source = SAMPLE.read_text(encoding="utf-8")
        mutations = (
            ('schema_version = 1', 'schema_version = true', "schema_version"),
            ('ssh_target = "spark-head"', 'ssh_target = "-oProxyCommand=sh"', "ssh_target"),
            ('hostname = "gx10-02"', 'hostname = "GX10-00.example"', "hostname"),
            ('ray_ip = "10.65.0.132"', 'ray_ip = "10.65.0.129"', "Ray IPv4"),
            ('forks = 4', 'forks = 0', "forks"),
            ('ray_port = 6379', 'ray_port = 65536', "ray_port"),
            ('[defaults.env]', 'unknown = true\n\n[defaults.env]', "unknown fields"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            inventory_path = Path(temporary) / "cluster.toml"
            for setting, invalid, message in mutations:
                with self.subTest(setting=setting):
                    inventory_path.write_text(source.replace(setting, invalid), encoding="utf-8")
                    with self.assertRaisesRegex(InventoryError, message):
                        load_inventory(inventory_path)

    def test_help_and_invalid_invocation_exit_status(self) -> None:
        for command, code in (
            (["--help"], 0), (["build", "patch", "--help"], 0), (["build", "controller"], 2),
            (["--config", "/unavailable/cluster.toml", "status"], 2),
        ):
            with self.subTest(command=command):
                completed = subprocess.run([sys.executable, str(ROOT / "cluster.py"), *command], capture_output=True)
                self.assertEqual(completed.returncode, code)


class AnsibleRunnerTests(unittest.TestCase):
    def test_unreachable_and_incomplete_events_fail_and_logs_are_ordered(self) -> None:
        fixture = """
import json
import os
import sys
from pathlib import Path

if sys.argv[1] == '--version':
    print('ansible-playbook [core test]')
else:
    phase = os.environ['DGX_CLUSTER_PHASE']
    events = [
        dict(host='gx10-02', task='Probe', status='unreachable', stderr='unreachable'),
        dict(host='gx10-00', task='Probe', status='ok', stdout='stopped'),
        dict(host='gx10-00', task='Complete cluster phase', status='ok'),
    ]
    with Path(os.environ['DGX_CLUSTER_EVENT_FILE']).open('w') as stream:
        for event in events:
            fields = dict(phase=phase, rc=None, stdout='', stderr='')
            print(json.dumps(fields | event), file=stream)
"""
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"HOME": temporary}):
            root = Path(temporary)
            executable = root / ".venv/bin/ansible-playbook"
            executable.parent.mkdir(parents=True)
            executable.write_text(f"#!{sys.executable}\n{fixture}", encoding="utf-8")
            executable.chmod(0o700)
            (root / "cluster_management/ansible").mkdir(parents=True)
            inventory = load_inventory(SAMPLE)
            _, profile, selected = inventory.select(None, ["gx10-00", "gx10-01", "gx10-02"])
            operation = Operation(["status"], ROOT)
            runner = AnsibleRunner(root, inventory, profile, operation)
            summary = io.StringIO()
            with contextlib.redirect_stdout(summary):
                self.assertFalse(runner.run("fixture.yml", {}, expected_hosts=selected).ok)
                runner.summarize()
            self.assertEqual(
                runner.outcomes["01-fixture"],
                {"gx10-00": "ok", "gx10-01": "incomplete", "gx10-02": "unreachable"},
            )
            self.assertLess(summary.getvalue().index("[gx10-00]"), summary.getvalue().index("[gx10-02]"))
            self.assertIn("stopped", (operation.directory / "node-gx10-00.log").read_text())
            saved = json.loads((operation.directory / "operation.json").read_text())
            self.assertEqual(saved["ansible_version"], "ansible-playbook [core test]")


if __name__ == "__main__":
    unittest.main()
