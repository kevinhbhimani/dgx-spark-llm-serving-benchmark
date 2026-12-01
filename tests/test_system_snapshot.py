"""Regression coverage for scripts/system_snapshot.py."""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest
from unittest import mock

from scripts import system_snapshot

# journalctl 255 prints this, exits 0, and lists no entries for a caller that
# cannot read the system journal.
UNREADABLE_JOURNAL_STDERR = (
    "Hint: You are currently not seeing messages from other users and the system.\n"
    "      Users in groups 'adm', 'systemd-journal' can see all messages.\n"
    "      Pass -q to turn off this notice."
)


class KernelErrorSnapshotTests(unittest.TestCase):
    def _snapshot(self, stderr: str) -> system_snapshot.JsonObject:
        completed = subprocess.CompletedProcess(
            args=["journalctl"], returncode=0, stdout="-- No entries --\n",
            stderr=stderr,
        )
        with mock.patch.object(system_snapshot.subprocess, "run",
                               return_value=completed):
            return system_snapshot.kernel_error_snapshot()

    def test_unreadable_journal_is_unavailable(self) -> None:
        result = self._snapshot(UNREADABLE_JOURNAL_STDERR)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("root", str(result["error"]))

    def test_readable_journal_without_errors_is_ok(self) -> None:
        result = self._snapshot("")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["stdout"], "-- No entries --")


class PlatformInventoryTests(unittest.TestCase):
    def test_docker_versions_and_storage_are_parsed(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["docker"], returncode=0,
            stdout='{"server_version":"test-version","storage_driver":"overlayfs",'
                   '"driver_status":[["driver-type","io.containerd.snapshotter.v1"]]}',
            stderr="",
        )
        with mock.patch.object(system_snapshot.subprocess, "run", return_value=completed) as query:
            result = system_snapshot.docker_snapshot()
        self.assertEqual(result["server_version"], "test-version")
        self.assertEqual(result["storage_driver"], "overlayfs")
        self.assertEqual(result["driver_status"], [["driver-type", "io.containerd.snapshotter.v1"]])
        self.assertEqual(query.call_args.args[0][:3], ["docker", "info", "--format"])

    def test_docker_query_failures_are_recorded_without_raising(self) -> None:
        for failure in (FileNotFoundError("synthetic missing docker"),
                        PermissionError("synthetic denied docker socket"),
                        subprocess.TimeoutExpired(["docker"], 30)):
            with self.subTest(failure=failure), mock.patch.object(
                system_snapshot.subprocess, "run", side_effect=failure
            ):
                result = system_snapshot.docker_snapshot()
                self.assertIn(result["status"], ("unavailable", "timeout"))
        for exit_code, stdout in ((1, ""), (0, "invalid JSON"), (0, "[]")):
            with self.subTest(exit_code=exit_code, stdout=stdout), mock.patch.object(
                system_snapshot.subprocess, "run", return_value=subprocess.CompletedProcess(
                    args=["docker"], returncode=exit_code, stdout=stdout, stderr="synthetic diagnostic",
                ),
            ):
                result = system_snapshot.docker_snapshot()
                self.assertIn(result["status"], ("error", "unavailable"))

    def test_host_inventory_preserves_firmware_and_docker_facts(self) -> None:
        docker: system_snapshot.JsonObject = {"server_version": "test-version"}
        bios: system_snapshot.JsonObject = {"bios_version": "test-bios"}
        gpu_firmware: system_snapshot.JsonObject = {"status": "ok", "stdout": "test-gpu-firmware"}
        with (
            mock.patch.object(system_snapshot.platform, "release", return_value="test-kernel"),
            mock.patch.object(system_snapshot, "firmware_snapshot", return_value=bios),
            mock.patch.object(system_snapshot, "docker_snapshot", return_value=docker),
            mock.patch.object(system_snapshot, "command_result", return_value=gpu_firmware),
            mock.patch.object(Path, "iterdir", return_value=iter([Path("/synthetic/rdma-device")])),
            mock.patch.object(system_snapshot, "read_text", return_value="test-rdma-firmware"),
        ):
            result = system_snapshot.host_platform_facts()
        self.assertEqual(result, {
            "kernel": "test-kernel", "firmware": bios,
            "rdma_firmware": {"rdma-device": "test-rdma-firmware"},
            "gpu_firmware": gpu_firmware, "docker": docker,
        })

    def test_unavailable_firmware_is_recorded_without_raising(self) -> None:
        with (
            mock.patch.object(system_snapshot, "read_text", return_value=None),
            mock.patch.object(Path, "iterdir", side_effect=PermissionError("synthetic denied sysfs")),
            mock.patch.object(system_snapshot.subprocess, "run", side_effect=FileNotFoundError()),
        ):
            result = system_snapshot.host_platform_facts()
        self.assertEqual(result["firmware"], {name: None for name in system_snapshot.DMI_FIELDS})
        self.assertIsNone(result["rdma_firmware"])
        for key in ("gpu_firmware", "docker"):
            inventory = result[key]
            if not isinstance(inventory, dict):
                self.fail(f"expected an inventory object for {key}")
            self.assertEqual(inventory["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
