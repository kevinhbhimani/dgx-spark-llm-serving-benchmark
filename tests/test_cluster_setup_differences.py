from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts.cluster_setup_differences import SETUP_DIFFERENCE_PREFIX, record_differences


ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_DIFFERENCE = {
    "field": "driver", "severity": "warning", "message": "synthetic driver difference",
    "values_by_node": {"192.0.2.1": "driver-a", "192.0.2.2": "driver-b"},
}


class DifferenceLogTests(unittest.TestCase):
    def test_checks_with_the_same_timestamp_keep_separate_logs(self) -> None:
        event = SETUP_DIFFERENCE_PREFIX + json.dumps(SYNTHETIC_DIFFERENCE)
        captured_at = datetime.datetime(2026, 12, 1, 18, 34, 56, 123456, tzinfo=datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            log_base_path = Path(temporary) / "logs/differences.jsonl"
            first_log = log_base_path.with_name("differences_20261201T183456.123456Z.jsonl")
            second_log = log_base_path.with_name("differences_20261201T183456.123456Z_1.jsonl")
            output = io.StringIO()
            with contextlib.redirect_stderr(output), mock.patch(
                "scripts.cluster_setup_differences.datetime.datetime"
            ) as clock:
                clock.now.return_value = captured_at
                record_differences(log_base_path, "Ray diagnostic\n" + event + "\n" + event, "/campaign/first")
                record_differences(log_base_path, event, "/campaign/second")
            first_records = [json.loads(line) for line in first_log.read_text().splitlines()]
            second_record = json.loads(second_log.read_text())
            self.assertCountEqual(log_base_path.parent.iterdir(), [first_log, second_log])
        records = [*first_records, second_record]
        self.assertEqual([record["campaign_out_dir"] for record in records],
                         ["/campaign/first", "/campaign/first", "/campaign/second"])
        for record in records:
            self.assertEqual(record["values_by_node"], SYNTHETIC_DIFFERENCE["values_by_node"])
            self.assertEqual(record["captured_at_utc"], captured_at.isoformat())
        self.assertIn("Ray diagnostic", output.getvalue())
        self.assertIn("WARNING: differences in driver", output.getvalue())
        self.assertIn(str(first_log), output.getvalue())
        self.assertIn(str(second_log), output.getvalue())
        self.assertNotIn("driver-a", output.getvalue())
        self.assertNotIn("Ray diagnostic", json.dumps(records))

    def test_no_differences_preserves_diagnostics_without_creating_a_log(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "logs/differences.jsonl"
            output = io.StringIO()
            with contextlib.redirect_stderr(output):
                record_differences(log_path, "Ray diagnostic\n", "")
            self.assertFalse(log_path.parent.exists())
            self.assertEqual(output.getvalue(), "Ray diagnostic\n")

    def test_malformed_difference_records_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "logs/differences.jsonl"
            for record in ("invalid JSON", "[]", '{"severity":"warning"}'):
                with self.subTest(record=record), self.assertRaises(ValueError):
                    record_differences(log_path, SETUP_DIFFERENCE_PREFIX + record, "")
            self.assertFalse(log_path.parent.exists())


class RuntimeCollectionLoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="cluster difference logging ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "scripts").mkdir()
        for name in ("connectx_env.sh", "load_env.sh", "runtime_defaults.sh",
                     "cluster_runtime_fingerprint.py", "cluster_setup_differences.py"):
            shutil.copy2(ROOT / "scripts" / name, self.root / "scripts" / name)
        (self.root / "commands").mkdir()
        docker = self.root / "commands/docker"
        docker.write_text(
            f"#!{sys.executable}\nimport os\nimport sys\n"
            'sys.stdout.write(os.environ["SYNTHETIC_RUNTIME"])\n'
            'sys.stderr.write(os.environ["SYNTHETIC_DIAGNOSTICS"])\n'
            'raise SystemExit(int(os.environ["SYNTHETIC_EXIT_CODE"]))\n', encoding="utf-8",
        )
        docker.chmod(0o755)
        self.log_base_path = self.root / "results/cluster_setup_differences.jsonl"

    def generated_log(self) -> Path:
        logs = list(self.log_base_path.parent.glob("cluster_setup_differences_*.jsonl"))
        self.assertEqual(len(logs), 1)
        return logs[0]

    def collect(self, exit_code: int = 0) -> subprocess.CompletedProcess[str]:
        difference = {**SYNTHETIC_DIFFERENCE, "severity": "error" if exit_code else "warning"}
        return subprocess.run(
            ["bash", "-c", 'set -eu; source "$1/scripts/connectx_env.sh"; collect_ray_runtime 2',
             "collection-test", str(self.root)],
            env={
                "PATH": str(self.root / "commands") + os.pathsep + os.defpath,
                "HOME": str(self.root), "OUT_DIR": str(self.root / "new-campaign"),
                "SYNTHETIC_RUNTIME": '[{"node_ip":"192.0.2.1"},{"node_ip":"192.0.2.2"}]',
                "SYNTHETIC_DIAGNOSTICS": "Ray diagnostic\n" + SETUP_DIFFERENCE_PREFIX + json.dumps(difference),
                "SYNTHETIC_EXIT_CODE": str(exit_code),
            },
            capture_output=True, text=True, check=False, timeout=10,
        )

    def test_success_keeps_runtime_stdout_and_a_dedicated_log(self) -> None:
        self.log_base_path.parent.mkdir()
        self.log_base_path.write_text("synthetic previous log\n", encoding="utf-8")
        result = self.collect()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"node_ip": "192.0.2.1"}, {"node_ip": "192.0.2.2"}])
        log_path = self.generated_log()
        record = json.loads(log_path.read_text())
        self.assertEqual(self.log_base_path.read_text(), "synthetic previous log\n")
        self.assertEqual(record["values_by_node"], SYNTHETIC_DIFFERENCE["values_by_node"])
        self.assertEqual(record["campaign_out_dir"], str(self.root / "new-campaign"))
        self.assertIn(str(log_path), result.stderr)
        self.assertNotIn("driver-a", result.stderr)
        self.assertFalse((self.root / "new-campaign").exists())

    def test_blocking_failure_is_logged_before_returning_its_status(self) -> None:
        result = self.collect(exit_code=3)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(json.loads(self.generated_log().read_text())["severity"], "error")
        self.assertIn("ERROR: differences in driver", result.stderr)

    def test_unwritable_difference_log_does_not_report_a_successful_check(self) -> None:
        self.log_base_path.parent.touch()
        result = self.collect()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("cannot record setup differences", result.stderr)
        self.assertIn("driver-a", result.stderr)


if __name__ == "__main__":
    unittest.main()
