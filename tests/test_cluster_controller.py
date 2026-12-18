from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

import cluster

from cluster_management.ansible_runner import AnsibleRunner, Event, PlayResult
from cluster_management.controller_wheel_lock import wheel_lock
from cluster_management.inventory import InventoryError, load_inventory
from cluster_management.operation import Operation
from cluster_management.transfer import VerifiedArtifact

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


class ControllerWheelhouseTests(unittest.TestCase):
    def test_native_builder_downloads_and_verifies_arm64_wheels(self) -> None:
        dockerfile = (ROOT / "cluster_management/Controller.Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM --platform=$BUILDPLATFORM python:3.12-slim AS wheelhouse", dockerfile)
        instructions = dockerfile.replace("\\\n", " ").splitlines()
        download = shlex.split(next(line for line in instructions if line.startswith("RUN python -m pip"))
                               .removeprefix("RUN ").split(" && ", 1)[0])
        verify = shlex.split(next(line for line in instructions if line.startswith("RUN --network=none "))
                             .removeprefix("RUN --network=none "))
        self.assertIn("--dry-run", verify)
        self.assertIn("--ignore-installed", verify)
        self.assertIn("--no-index", verify)
        with tempfile.TemporaryDirectory(prefix="controller-wheel-test-") as temporary:
            directory = Path(temporary)
            available = directory / "available"
            available.mkdir()
            wheels = directory / "wheels"
            versions = directory / "versions.txt"
            versions.write_text("fixture-controller==1.0\n", encoding="utf-8")
            for architecture in ("aarch64", "x86_64"):
                tag = f"cp312-cp312-manylinux_2_28_{architecture}"
                with zipfile.ZipFile(available / f"fixture_controller-1.0-{tag}.whl", "w") as wheel:
                    wheel.writestr("fixture_controller-1.0.dist-info/METADATA",
                                   "Metadata-Version: 2.1\nName: fixture-controller\nVersion: 1.0\n")
                    wheel.writestr("fixture_controller-1.0.dist-info/WHEEL",
                                   f"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: {tag}\n")
                    wheel.writestr("fixture_controller-1.0.dist-info/RECORD", "")
            download[0] = sys.executable
            download[download.index("--dest") + 1] = str(wheels)
            download[download.index("--requirement") + 1] = str(versions)
            downloaded = subprocess.run(
                [*download, "--no-index", "--find-links", str(available)],
                capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(downloaded.returncode, 0, downloaded.stdout + downloaded.stderr)
            self.assertEqual([path.name for path in wheels.iterdir()],
                             ["fixture_controller-1.0-cp312-cp312-manylinux_2_28_aarch64.whl"])
            lock = directory / "controller-requirements.lock"
            lock.write_text(wheel_lock(versions, wheels), encoding="utf-8")
            verify[0] = sys.executable
            verify[verify.index("--find-links") + 1] = str(wheels)
            verify[verify.index("--requirement") + 1] = str(lock)
            verified = subprocess.run(verify, capture_output=True, text=True, check=False, timeout=30)
            self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
            with next(wheels.iterdir()).open("ab") as wheel:
                wheel.write(b"corrupted fixture")
            rejected = subprocess.run(verify, capture_output=True, text=True, check=False, timeout=30)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("hash", rejected.stderr.lower())


class AnsibleRunnerTests(unittest.TestCase):
    def test_release_preflight_preserves_literals_and_blocks_mutation(self) -> None:
        playbook = ROOT / "cluster_management/ansible/release.yml"
        invocation = yaml.safe_load(playbook.read_text(encoding="utf-8"))[0]["vars"]["cluster_release_entrypoint"]
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"HOME": temporary}):
            root = Path(temporary)
            artifact = root / "{{ fixture }} bundle"
            artifact.mkdir()
            config = root / "cluster.toml"
            cache = "~/cache with $ and {{ braces }}"
            source = "~/source with {{ braces }}"
            contents = SAMPLE.read_text(encoding="utf-8")
            contents = contents.replace('"/opt/shared/llm-benchmarking"', json.dumps(temporary))
            contents = contents.replace('"~/dgx-spark-llm-serving-benchmark"', json.dumps(source))
            contents = contents.replace("[defaults.env]", f"[defaults.env]\nHF_CACHE = {json.dumps(cache)}")
            config.write_text(contents, encoding="utf-8")
            inventory = load_inventory(config)
            selection = inventory.select("all", ["gx10-00"])
            backend = root / "cluster-release.pyz"
            backend.write_text(
                'import json, os, sys\nprint(json.dumps([sys.argv[1:], os.environ["HF_CACHE"]]))\n',
                encoding="utf-8",
            )
            runner = Mock(spec=AnsibleRunner)
            runner.run.return_value = PlayResult(False, [], "", "")
            options = cluster.parser().parse_args(["install", str(artifact)], namespace=cluster.Options())
            operation = Operation(["install", str(artifact)], ROOT)
            with (
                patch.object(cluster, "ROOT", root),
                patch.object(cluster, "AnsibleRunner", return_value=runner),
                patch("cluster_management.release.inspect_artifact", return_value=VerifiedArtifact("1" * 64, "bundle")),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertFalse(cluster.run_nodes(options, inventory, *selection, operation))
            runner.run.assert_called_once()
            variables = runner.run.call_args.args[1]
            self.assertTrue(variables["cluster_release_check"])
            self.assertNotIn("{{", json.dumps(variables))
            encoded = variables["cluster_release_requests"]["gx10-00"]
            payload = json.loads(base64.b64decode(encoded))
            result = subprocess.run(
                [sys.executable, "-c", invocation, str(backend), encoded, "--check"],
                capture_output=True, check=True, text=True,
            )
            self.assertEqual(json.loads(result.stdout), [payload["arguments"] + ["--check"], cache])
            self.assertIn(source, payload["arguments"])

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


class DeploymentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        self.config = self.root / "fixture inventory.toml"
        self.shared = self.root / "shared"
        self.artifact = self.shared / "fixture artifact"
        self.artifact.mkdir(parents=True)
        self.config.write_text(
            SAMPLE.read_text(encoding="utf-8").replace('"/opt/shared/llm-benchmarking"', json.dumps(str(self.shared))),
            encoding="utf-8",
        )
        (self.root / "cluster-release.pyz").touch()
        self.enterContext(patch.object(cluster, "ROOT", self.root))
        self.enterContext(patch("cluster_management.inventory.socket.gethostname", return_value="gx10-00"))
        self.runner = Mock(spec=AnsibleRunner)
        self.runner.run.side_effect = self.run_playbook
        self.enterContext(patch("cluster_management.deploy.AnsibleRunner", return_value=self.runner))
        self.inspect = self.enterContext(patch("cluster_management.release.inspect_artifact"))
        self.calls: list[str] = []
        self.release_commands: list[str] = []
        self.is_running = True
        self.failing_phase = ""

    def run_playbook(
        self, playbook: str, variables: dict[str, object], *, expected_hosts: tuple[str, ...],
    ) -> PlayResult:
        self.assertEqual(expected_hosts, ("gx10-01",))
        host = expected_hosts[0]
        if playbook == "release.yml":
            phase = "release-check" if variables["cluster_release_check"] else "release-apply"
            self.calls.append(phase)
            requests = variables["cluster_release_requests"]
            assert isinstance(requests, dict)
            payload = json.loads(base64.b64decode(requests[host]))
            self.release_commands.append(payload["arguments"][0])
            self.assertEqual(payload["arguments"][4], str(self.artifact))
            self.assertFalse(self.is_running)
            return PlayResult(phase != self.failing_phase, [], "", "")

        self.assertEqual(playbook, "lifecycle.yml")
        action = str(variables["cluster_lifecycle_action"])
        self.calls.append(action)
        if action == self.failing_phase:
            return PlayResult(False, [], "", "fixture failure")
        response: dict[str, object] = {}
        if action == "inspect":
            response = {
                "id": "fixture-container" if self.is_running else "", "settings": "current",
                "state": "running" if self.is_running else "stopped",
                "members": ["10.65.0.130"] if self.is_running else [],
            }
        elif action == "stop":
            self.is_running = False
        elif action == "configure-preflight":
            response = {"settings": "drift"}
        elif action == "start-check":
            response = {"runtime": {"ray_version": "fixture"}, "conforms": False}
        elif action == "start":
            self.is_running = True
        events: list[Event] = [{
            "host": host, "task": "Run node lifecycle action", "status": "ok", "stdout": json.dumps(response),
            "stderr": "", "rc": 0, "phase": action,
        }]
        return PlayResult(True, events, "", "")

    def deploy(self, *flags: str) -> tuple[int, str, dict[str, object]]:
        self.calls.clear()
        self.release_commands.clear()
        self.is_running = True
        state_directory = self.root / ".local/state/dgx-cluster"
        previous_records = set(state_directory.glob("*/operation.json"))
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            exit_code = cluster.main([
                "--config", str(self.config), "--profile", "pair", "deploy", self.artifact.name,
                "--nodes", "gx10-01", *flags,
            ])
        record, = set(state_directory.glob("*/operation.json")) - previous_records
        return exit_code, output.getvalue(), json.loads(record.read_text(encoding="utf-8"))

    def test_bundle_and_patch_pass_all_gates(self) -> None:
        for artifact, command in (
            (VerifiedArtifact("1" * 64, "bundle"), "install"), (VerifiedArtifact("1" * 64, "patch"), "patch"),
        ):
            with self.subTest(kind=artifact.kind):
                self.inspect.return_value = artifact
                exit_code, output, record = self.deploy()
                self.assertEqual(exit_code, 0, output)
                self.assertEqual(self.release_commands, [command, command])
                self.assertEqual(self.calls, [
                    "inspect", "stop-check", "stop", "release-check", "release-apply", "configure-preflight",
                    "configure", "inspect", "start-check", "start", "membership",
                ])
                self.assertEqual(record["release_command"], command)
                self.assertEqual(record["artifact_identity"], "1" * 64)
                self.assertEqual(record["nodes"], ["gx10-01"])

    def test_preview_checks_artifact_and_stop_without_mutation(self) -> None:
        self.inspect.return_value = VerifiedArtifact("1" * 64, "bundle")
        exit_code, output, record = self.deploy("--check")
        self.assertEqual(exit_code, 0, output)
        self.assertEqual(self.calls, ["inspect", "stop-check"])
        self.assertIn("Would stop gx10-01", output)
        self.assertIn("preflight runs after stop", output)
        self.assertEqual(record["deployment_mode"], "check")

    def test_failed_gate_stops_the_pipeline_and_records_a_retry_command(self) -> None:
        self.inspect.return_value = VerifiedArtifact("1" * 64, "bundle")
        for phase, gate_name, retry_arguments in (
            ("stop-check", "stop", ["stop"]),
            ("release-check", "install preflight", ["install", str(self.artifact), "--check"]),
            ("release-apply", "install", ["install", str(self.artifact)]),
            ("configure", "configure", ["configure"]),
            ("membership", "start", ["start"]),
        ):
            with self.subTest(phase=phase):
                self.failing_phase = phase
                exit_code, output, record = self.deploy()
                self.assertEqual(exit_code, 1, output)
                self.assertEqual(self.calls[-1], phase)
                gates = record["deployment_gates"]
                assert isinstance(gates, list)
                self.assertEqual(gates[-1]["name"], gate_name)
                self.assertEqual(gates[-1]["status"], "failed")
                self.assertEqual(shlex.split(gates[-1]["retry"]), [
                    str(self.root / "cluster.py"), "--config", str(self.config), "--profile", "pair",
                    *retry_arguments, "--nodes", "gx10-01",
                ])
                self.assertIn(f"[deploy] {gate_name} failed", output)

    def test_controller_artifact_is_rejected_before_stop(self) -> None:
        self.inspect.return_value = VerifiedArtifact("1" * 64, "controller")
        exit_code, output, _ = self.deploy()
        self.assertEqual(exit_code, 1, output)
        self.assertIn("install-controller.sh", output)
        self.assertEqual(self.calls, [])

    def test_artifact_symlink_outside_shared_root_is_rejected_before_stop(self) -> None:
        self.artifact = self.shared / "outside link"
        self.artifact.symlink_to(self.root, target_is_directory=True)
        exit_code, output, _ = self.deploy()
        self.assertEqual(exit_code, 1, output)
        self.assertIn("Use an artifact under shared_root", output)
        self.inspect.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_config_deploy_stops_previous_topology_then_applies_new_inventory(self) -> None:
        self.inspect.return_value = VerifiedArtifact("1" * 64, "config")
        proposed = self.config.read_text().replace(
            'nodes = ["gx10-00", "gx10-01", "gx10-02", "gx10-03"]',
            'nodes = ["gx10-00", "gx10-01", "gx10-02"]',
        )
        (self.artifact / "cluster.toml").write_text(proposed)
        self.runner.run.side_effect = None
        self.runner.run.return_value = PlayResult(True, [], "", "")
        with patch("cluster_management.deploy.operate", return_value=True) as operate:
            result = cluster.main(["--config", str(self.config), "deploy", self.artifact.name])
        self.assertEqual(result, 0)
        actions = [(call.args[4], call.args[3]) for call in operate.call_args_list]
        old_nodes = ("gx10-00", "gx10-01", "gx10-02", "gx10-03")
        new_nodes = old_nodes[:-1]
        self.assertEqual(actions, [
            ("configure", new_nodes), ("stop", old_nodes), ("configure", new_nodes), ("start", new_nodes),
        ])
        self.assertEqual(self.config.read_text(), proposed)
        self.assertEqual(self.runner.run.call_count, 3)
        for call in self.runner.run.call_args_list:
            self.assertEqual(call.kwargs["expected_hosts"], new_nodes)

    def test_full_deploy_can_install_against_embedded_replacement_inventory(self) -> None:
        self.inspect.return_value = VerifiedArtifact("1" * 64, "bundle")
        proposed = self.config.read_text().replace(
            'nodes = ["gx10-00", "gx10-01", "gx10-02", "gx10-03"]',
            'nodes = ["gx10-00", "gx10-01", "gx10-02"]',
        )
        (self.artifact / "cluster.toml").write_text(proposed)
        self.runner.run.side_effect = None
        self.runner.run.return_value = PlayResult(True, [], "", "")
        with patch("cluster_management.deploy.operate", return_value=True) as operate:
            result = cluster.main(["--config", str(self.config), "deploy", self.artifact.name])
        self.assertEqual(result, 0)
        old_nodes = ("gx10-00", "gx10-01", "gx10-02", "gx10-03")
        new_nodes = old_nodes[:-1]
        self.assertEqual([(call.args[4], call.args[3]) for call in operate.call_args_list], [
            ("stop", old_nodes), ("configure", new_nodes), ("start", new_nodes),
        ])
        self.assertEqual(self.config.read_text(), proposed)
        self.assertEqual(self.runner.run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
