"""Fixture tests for offline cluster transfers."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import ctypes
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys

import tempfile
import unittest
from unittest.mock import patch

from cluster_management import transfer


def checksum(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def artifact(root: Path, wheel_contents: bytes = b"synthetic wheel") -> Path:
    files = {
        "controller-release.json": json.dumps({
            "schema_version": 1, "platform": "linux/arm64", "python": "3.12", "ansible_core": "2.19.8",
        }).encode(),
        "cluster-release.pyz": b"fixture harness backend",
        "cluster_management/ansible/ansible.cfg": b"fixture Ansible configuration",
        "cluster.py": b"fixture entry point",
        "install-controller.sh": b"fixture installer",
        "cluster_management/controller-requirements.lock": b"fixture lock",
        "wheels/ansible_core.whl": wheel_contents,
    }
    return write_artifact_files(root, files)


def write_artifact_files(root: Path, files: dict[str, bytes]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    (root / "SHA256SUMS").write_text(
        "".join(f"{checksum(content)}  {name}\n" for name, content in sorted(files.items())),
        encoding="utf-8",
    )
    return root


def result(root: Path, content: str = "fixture output") -> Path:
    (root / "results" / "empty").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / ".hidden").write_text(content, encoding="utf-8")
    (root / ".hidden").chmod(0o640)
    os.utime(root / ".hidden", (1_700_000_000, 1_700_000_000))
    (root / "logs" / "last").symlink_to("../.hidden")
    return root


@unittest.skipUnless(shutil.which("rsync"), "rsync is required for the local transfer fixture")
class TestClusterTransfers(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tmp_path = self.root
        self.addCleanup(os.chdir, Path.cwd())
        if shutil.which("rsync") is None:
            self.skipTest("rsync is required for the local transfer fixture")
        commands = tmp_path / "commands"
        commands.mkdir()
        ssh = commands / "ssh"
        ssh.write_text(
            f"#!{sys.executable}\n"
            "import os, shlex, sys\n"
            "command = shlex.split(' '.join(sys.argv[sys.argv.index('spark-fixture') + 1:]))\n"
            "if command[:2] != ['python3', '-'] and '--server' not in command:\n"
            "    raise SystemExit('unexpected fixture SSH command')\n"
            "if command[0] == 'python3':\n"
            "    command[0] = sys.executable\n"
            "os.execvp(command[0], command)\n",
            encoding="utf-8",
        )
        ssh.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"PATH": f"{commands}:{os.environ['PATH']}", "HOME": str(tmp_path)}))

    def test_disk_and_head_publication_is_atomic_and_idempotent(self) -> None:
        tmp_path = self.root
        source = artifact(tmp_path / "release")
        disk = tmp_path / "disk"
        disk.mkdir()
        assert "would publish" in transfer.push_artifact(source, "unreachable", "/unused", disk, True).summary
        assert list(disk.iterdir()) == []
        assert "published" in transfer.push_artifact(source, "unreachable", "/unused", disk, False).summary
        assert "already published" in transfer.push_artifact(source, "unreachable", "/unused", disk, False).summary
        root = tmp_path / "shared"
        assert "would publish" in transfer.stage_artifact(disk / source.name, root, True).summary
        assert not root.exists()
        assert "published" in transfer.stage_artifact(disk / source.name, root, False).summary
        assert "already published" in transfer.stage_artifact(root / source.name, root, False).summary
        conflict = artifact(tmp_path / "updated" / source.name, b"new wheel")
        with self.assertRaisesRegex(transfer.TransferError, "destination conflict"):
            transfer.stage_artifact(conflict, root, False)
        assert transfer.verify_artifact(root / source.name) == transfer.verify_artifact(source)


    def test_ssh_push_bootstraps_without_installed_controller(self) -> None:
        tmp_path = self.root
        source = artifact(tmp_path / "controller 001; example")
        remote_dir = "~/head inbox's data"
        assert "would publish" in transfer.push_artifact(source, "spark-fixture", remote_dir, None, True).summary
        assert not (tmp_path / "head inbox's data").exists()
        assert "published" in transfer.push_artifact(source, "spark-fixture", remote_dir, None, False).summary
        destination = tmp_path / "head inbox's data" / source.name
        assert transfer.verify_artifact(destination) == transfer.verify_artifact(source)
        assert "already published" in transfer.push_artifact(source, "spark-fixture", remote_dir, None, False).summary

    def test_config_artifact_replaces_only_its_slot(self) -> None:
        from offline.cluster_release import build_config_patch

        checkout = self.root / "checkout"
        (checkout / "configs").mkdir(parents=True)
        matrix = checkout / "configs/models.yaml"
        inventory = self.root / "cluster.toml"
        inventory.write_text("schema_version = 1\n")
        matrix.write_text("models: []\n")
        first = self.root / "first"
        build_config_patch(checkout, inventory, first)
        matrix.write_text("models: [fixture]\n")
        second = self.root / "second"
        build_config_patch(checkout, inventory, second)
        shared = self.root / "shared"
        transfer.stage_artifact(first, shared, False)
        destination = shared / "config-patch"
        self.assertEqual(transfer.verify_artifact(destination), transfer.verify_artifact(first))
        self.assertIn("would publish", transfer.stage_artifact(second, shared, True).summary)
        self.assertEqual(transfer.verify_artifact(destination), transfer.verify_artifact(first))
        transfer.push_artifact(second, "spark-fixture", str(shared), None, False)
        self.assertEqual(transfer.verify_artifact(destination), transfer.verify_artifact(second))

        def unavailable_exchange(*arguments: object) -> int:
            ctypes.set_errno(errno.EOPNOTSUPP)
            return -1

        with patch.object(transfer, "_rename_function", return_value=unavailable_exchange):
            transfer.stage_artifact(first, shared, False)
        self.assertEqual(transfer.verify_artifact(destination), transfer.verify_artifact(first))
        self.assertTrue(first.is_dir())
        self.assertTrue(second.is_dir())

    def test_head_receipt_records_observed_drift_and_inventory_hash(self) -> None:
        node = self.root / "node"
        node.mkdir()
        config = self.root / "cluster.toml"
        config.write_text("schema_version = 1\n")
        tracked = node / "source.py"
        tracked.write_text("modified fixture\n")
        receipt = {
            "cluster_runtime": {"fixture": True},
            "files": [{"path": "source.py", "kind": "file", "mode": 0o644, "content": checksum(b"original\n")}],
        }
        (node / ".offline-release.json").write_text(json.dumps(receipt))
        observed = transfer.deployed_receipt("spark-fixture", str(node), str(config))
        self.assertEqual(observed["observed_source_drift"], ["source.py"])
        self.assertEqual(observed["observed_config_sha256"], checksum(config.read_bytes()))
        relayed = transfer.deployed_receipt("spark-fixture", str(node), str(config), ray_head_target="spark-fixture")
        self.assertEqual(relayed, observed)


    def test_artifact_rejects_invalid_ledger_and_unchecked_content(self) -> None:
        tmp_path = self.root
        source = artifact(tmp_path / "release")
        self.assertEqual(transfer.inspect_artifact(source).kind, "controller")
        (source / "extra").write_text("unchecked", encoding="utf-8")
        with self.assertRaisesRegex(transfer.TransferError, "unchecked artifact files"):
            transfer.verify_artifact(source)
        (source / "extra").unlink()
        with (source / "SHA256SUMS").open("a", encoding="utf-8") as ledger:
            ledger.write(f"{'a' * 64}  ../outside\n")
        with self.assertRaisesRegex(transfer.TransferError, "unsafe or duplicate checksum path"):
            transfer.verify_artifact(source)


    def test_legacy_full_bundle_keeps_lock_inside_source_archive(self) -> None:
        files = {
            "vllm-ray-image.tar.gz": b"synthetic Docker archive bytes",
            "dgx-spark-benchmark-src.tar.gz": b"synthetic harness archive bytes",
            "install_offline.sh": b"fixture installer",
            "source_release.py": b"fixture source backend",
            "wheels/client.whl": b"synthetic wheel",
        }
        files["BUNDLE_INFO"] = (
            "bundle_format=2\n"
            "target_platform=linux/arm64\n"
            "target_arch=aarch64\n"
            "requirements_file=requirements.lock\n"
            f"requirements_sha256={checksum(b'synthetic requirements')}\n"
            "image_archive=vllm-ray-image.tar.gz\n"
            "source_archive=dgx-spark-benchmark-src.tar.gz\n"
            "model_cache_archive=none\n"
        ).encode()
        bundle = write_artifact_files(self.root / "bundle", files)
        self.assertEqual(transfer.inspect_artifact(bundle), transfer.VerifiedArtifact(
            checksum((bundle / "SHA256SUMS").read_bytes()), "bundle",
        ))

    def test_snapshot_wheels_match_declared_runtime(self) -> None:
        source_content = b"synthetic archive bytes"
        source_hash = checksum(b"[]")
        source = {
            "schema_version": 1, "files": [], "source_sha256": source_hash,
            "archive_sha256": checksum(source_content), "is_delta": False,
        }
        required = {
            "image_config_digest": "sha256:" + "1" * 64,
            "client_lock_sha256": "2" * 64, "wheelhouse": {"wheels/client1.whl": "3" * 64},
        }
        lock = b"synthetic dependency lock"
        wheel = b"synthetic wheel"
        resulting = {
            **required, "client_lock_sha256": checksum(lock), "wheelhouse": {"wheels/client2.whl": checksum(wheel)},
        }
        metadata = {
            "schema_version": 2, "kind": "source-snapshot", "required_runtime": required,
            "resulting_runtime": resulting, "target_source_sha256": source_hash, "reference_artifact_sha256": "4" * 64,
        }
        files = {
            "PATCH_INFO.json": json.dumps(metadata).encode(),
            "SOURCE_RELEASE.json": json.dumps(source).encode(),
            "dgx-spark-benchmark-src.tar.gz": source_content,
            "requirements.lock": lock,
            "wheels/client2.whl": wheel,
        }
        snapshot = write_artifact_files(self.root / "snapshot", files)
        self.assertEqual(transfer.inspect_artifact(snapshot), transfer.VerifiedArtifact(
            checksum((snapshot / "SHA256SUMS").read_bytes()), "patch",
        ))
        files["wheels/client2.whl"] = b"mismatched fixture wheel"
        invalid = write_artifact_files(self.root / "mismatched", files)
        with self.assertRaisesRegex(transfer.TransferError, "snapshot client lock or wheelhouse differs"):
            transfer.verify_artifact(invalid)

    def test_results_preserve_contents_and_support_all_destinations(self) -> None:
        tmp_path = self.root
        remote_root = tmp_path / "remote"
        source = result(remote_root / "run example")
        (source / "results" / "campaign_manifest.json").write_text("fixture seal", encoding="utf-8")
        workstation = tmp_path / "workstation"
        workstation.mkdir()
        os.chdir(workstation)
        preview = io.StringIO()
        with redirect_stdout(preview):
            transfer.pull_results(source.name, None, "spark-fixture", "~/remote", True)
        assert list(workstation.iterdir()) == []
        assert "campaign seal present" in preview.getvalue()
        transfer.pull_results(source.name, None, "spark-fixture", "~/remote", False)
        copied = workstation / source.name
        assert (copied / "results" / "empty").is_dir()
        assert (copied / "logs" / "last").readlink() == Path("../.hidden")
        assert (copied / ".hidden").stat().st_mtime_ns == (source / ".hidden").stat().st_mtime_ns
        assert (copied / ".hidden").stat().st_mode == (source / ".hidden").stat().st_mode
        assert (copied / "results" / "campaign_manifest.json").read_text() == "fixture seal"
        explicit = tmp_path / "exports" / "renamed"
        transfer.pull_results(str(source), explicit, "spark-fixture", "~/remote", False)
        assert (explicit / ".hidden").read_text() == "fixture output"
        with self.assertRaisesRegex(transfer.TransferError, "destination conflict"):
            transfer.pull_results(str(source), explicit, "spark-fixture", "~/remote", False)


    def test_sync_skips_existing_and_retries_only_failed_names(self) -> None:
        tmp_path = self.root
        remote = tmp_path / "remote"
        result(remote / "already")
        result(remote / "good")
        broken = result(remote / "broken")
        (broken / "escape").symlink_to("../good")
        (remote / "alias").symlink_to("good")
        (remote / ".dgx-transfer-in-progress").mkdir()
        local = tmp_path / "local"
        local.mkdir()
        (local / "already").symlink_to("missing")
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            assert not transfer.pull_sync(local, "spark-fixture", str(remote), False)
        assert "skipped 'already'" in stdout.getvalue()
        assert "unsealed" in stdout.getvalue()
        assert "failed 'broken'" in stderr.getvalue()
        assert sorted(path.name for path in local.iterdir() if not path.name.startswith(".dgx-transfer-")) == [
            "already", "good",
        ]
        (broken / "escape").unlink()
        retry = io.StringIO()
        with redirect_stdout(retry):
            assert transfer.pull_sync(local, "spark-fixture", str(remote), False)
        assert "skipped 'good'" in retry.getvalue()
        assert (local / "broken" / ".hidden").is_file()
        assert (local / "already").is_symlink()


    def test_failed_transfer_keeps_partial_and_does_not_publish(self) -> None:
        tmp_path = self.root
        source = result(tmp_path / "remote" / "run")
        destination = tmp_path / "destination"
        copy = transfer._run_copy
        partials: list[Path] = []

        def interrupt_copy(remote: str, partial: str, *, remote_lock: Path | None = None) -> None:
            partials.append(Path(partial))
            (Path(partial) / ".hidden").write_text("truncated", encoding="utf-8")
            raise transfer.TransferError("fixture interrupted transfer")

        self.enterContext(patch.object(transfer, "_run_copy", interrupt_copy))
        with self.assertRaisesRegex(transfer.TransferError, "interrupted"):
            transfer.pull_results(str(source), destination, "spark-fixture", "~/remote", False)
        assert not destination.exists()
        assert (partials[0] / ".hidden").read_text() == "truncated"

        def resume_copy(remote: str, partial: str, *, remote_lock: Path | None = None) -> None:
            assert Path(partial) == partials[0]
            copy(remote, partial, remote_lock=remote_lock)

        self.enterContext(patch.object(transfer, "_run_copy", resume_copy))
        transfer.pull_results(str(source), destination, "spark-fixture", "~/remote", False)
        assert (destination / ".hidden").read_text() == "fixture output"


    def test_changing_result_and_concurrent_destination(self) -> None:
        tmp_path = self.root
        source = result(tmp_path / "remote" / "run")
        copy = transfer._run_copy
        destination = tmp_path / "destination"

        def changed_copy(remote: str, partial: str, *, remote_lock: Path | None = None) -> None:
            copy(remote, partial, remote_lock=remote_lock)
            (source / ".hidden").write_text("updated fixture", encoding="utf-8")

        self.enterContext(patch.object(transfer, "_run_copy", changed_copy))
        with self.assertRaisesRegex(transfer.TransferError, "result source changed"):
            transfer.pull_results(str(source), destination, "spark-fixture", "~/remote", False)
        assert not destination.exists()

        def concurrent_copy(remote: str, partial: str, *, remote_lock: Path | None = None) -> None:
            copy(remote, partial, remote_lock=remote_lock)
            destination.symlink_to("other")

        self.enterContext(patch.object(transfer, "_run_copy", concurrent_copy))
        with self.assertRaises(FileExistsError):
            transfer.pull_results(str(source), destination, "spark-fixture", "~/remote", False)
        assert destination.readlink() == Path("other")


    def test_atomic_prerequisite_failures_precede_copy(self) -> None:
        tmp_path = self.root
        source = result(tmp_path / "remote" / "run")
        destination = tmp_path / "destination"

        def unavailable(staged: Path, final: Path) -> None:
            raise transfer.TransferError("fixture filesystem lacks atomic no-replace publication")

        def unexpected_copy(remote: str, partial: str, *, remote_lock: Path | None = None) -> None:
            self.fail("transfer began before probing the destination filesystem")

        self.enterContext(patch.object(transfer, "publish_no_replace", unavailable))
        self.enterContext(patch.object(transfer, "_run_copy", unexpected_copy))
        with self.assertRaisesRegex(transfer.TransferError, "atomic no-replace publication"):
            transfer.pull_results(str(source), destination, "spark-fixture", "~/remote", False)
        assert not destination.exists()


    def test_relative_source_and_link_resolution_cannot_escape(self) -> None:
        tmp_path = self.root
        remote = tmp_path / "remote"
        remote.mkdir()
        outside = result(tmp_path / "outside" / "result")
        (remote / "outside").symlink_to(outside.parent)
        with self.assertRaisesRegex(transfer.TransferError, "relative result path escapes"):
            transfer.pull_results("outside/result", None, "spark-fixture", "~/remote", True)
        run = result(remote / "run")
        (run / "same").symlink_to(".")
        (run / "escape").symlink_to("same/../outside")
        with self.assertRaisesRegex(transfer.TransferError, "symlink escapes"):
            transfer.pull_results("run", None, "spark-fixture", "~/remote", True)
