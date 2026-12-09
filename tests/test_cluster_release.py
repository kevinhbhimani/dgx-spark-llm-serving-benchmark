from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock
import zipfile

from offline import cluster_release as release
from offline import source_release as source


IMAGE_ID = "sha256:" + "1" * 64
FINGERPRINT = "sha256:" + "2" * 64
DISTRIBUTIONS = "3" * 64


class ClusterReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="cluster-release-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.write("scripts/ray-runtime-constraints.txt", "ray==2.56.0\n")
        self.write("scripts/runtime_defaults.sh", "fixture\n")
        self.write("scripts/connectx_env.sh", 'export CAMPAIGN_LOCK_FILE="$FIXTURE_LOCK_PATH"\n')
        self.write("offline/Dockerfile.ray", "FROM synthetic\n")
        self.write("requirements.lock", "fixture==1.0\n")
        self.write("old.py", "old_fixture = True\n")
        self.bundle = self.build_bundle("bundle-old")
        self.write("independent.py", "independent_fixture = True\n")
        self.second_bundle = self.build_bundle("bundle-independent")
        self.write("target.py", "target_fixture = True\n")
        (self.checkout / "old.py").unlink()
        (self.checkout / "independent.py").unlink()
        self.patch = self.root / "patch"
        release.build_patch(self.checkout, self.bundle, self.patch, False)
        shell_environment = mock.patch.dict(os.environ, {"FIXTURE_LOCK_PATH": str(self.root / "fixture.lock")})
        shell_environment.start()
        self.addCleanup(shell_environment.stop)
        for name, result in {
            "check_idle": None, "verify_python": None, "load_image": (IMAGE_ID, FINGERPRINT),
            "find_image": (IMAGE_ID, FINGERPRINT),
        }.items():
            patcher = mock.patch.object(release, name, return_value=result)
            patcher.start()
            self.addCleanup(patcher.stop)
        verification = mock.patch.object(release, "verify_live_runtime", side_effect=self.verify_client)
        verification.start()
        self.addCleanup(verification.stop)
        patcher = mock.patch.object(release, "create_client", side_effect=self.create_client)
        self.client_creations = patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name: str, text: str) -> None:
        path = self.checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def wheel(self, directory: Path, version: str) -> None:
        directory.mkdir(exist_ok=True)
        with zipfile.ZipFile(directory / f"fixture-{version}-py3-none-any.whl", "w") as archive:
            archive.writestr("fixture/__init__.py", f"version = {version!r}\n")

    def build_bundle(self, name: str) -> Path:
        bundle = self.root / name
        bundle.mkdir()
        source.source_snapshot(self.checkout, bundle / source.SOURCE_ARCHIVE)
        (bundle / "vllm-ray-image.tar.gz").write_bytes(b"synthetic image fixture")
        self.wheel(bundle / "wheels", "1.0")
        parameters = {
            "bundle_format": "2", "derived_image": "synthetic:fixture", "derived_config_digest": IMAGE_ID,
            "ray_version": "2.56.0", "target_platform": "linux/arm64", "target_arch": "aarch64",
            "target_python": "3.12", "requirements_file": "requirements.lock",
            "requirements_sha256": source.sha256_file(self.checkout / "requirements.lock"),
            "image_archive": "vllm-ray-image.tar.gz", "source_archive": source.SOURCE_ARCHIVE,
            "model_cache_archive": "none",
        }
        (bundle / "BUNDLE_INFO").write_text("".join(f"{key}={value}\n" for key, value in parameters.items()))
        release.write_ledger(bundle)
        return bundle

    def create_client(self, artifact: release.Artifact, runtime: release.Runtime, environment: Path, lock: Path,
                      stage: Path, manifest: Path) -> str:
        manifest.write_text("{}")
        (environment / "fixture-installed-version").write_text(lock.read_text())
        return DISTRIBUTIONS

    def verify_client(self, root: Path, stage: Path, runtime: release.Runtime, manifest: Path,
                      receipt: dict[str, object] | None = None) -> tuple[str, str, str]:
        manifest.write_text("{}")
        return IMAGE_ID, FINGERPRINT, DISTRIBUTIONS

    def command(self, command: release.TransactionCommand, node: Path, artifact: Path,
                *, check: bool = False) -> None:
        identity = source.sha256_file(artifact / source.CHECKSUM_FILENAME)
        release.node_operation(command, node, artifact, identity, "vllm-spark", check)

    def test_snapshot_converges_different_baselines_and_keeps_local_files(self) -> None:
        for name, bundle in (("first", self.bundle), ("second", self.second_bundle)):
            with self.subTest(node=name):
                node = self.root / name
                self.command("install", node, bundle, check=True)
                self.assertFalse(node.exists())
                self.command("install", node, bundle)
                venv = (node / ".venv").resolve()
                (node / ".env").write_text("LOCAL_VALUE=1\n")
                (node / "results").mkdir()
                (node / "results/fixture.txt").write_text("synthetic result\n")
                (node / "untracked.txt").write_text("keep\n")
                previous = source.Release.read(node / source.RECEIPT_FILENAME)
                self.command("patch", node, self.patch, check=True)
                self.assertEqual(source.Release.read(node / source.RECEIPT_FILENAME), previous)
                self.command("patch", node, self.patch)
                self.command("patch", node, self.patch)
                installed = source.Release.read(node / source.RECEIPT_FILENAME)
                self.assertEqual(installed.source_sha256, source.Release.read(self.patch / source.RELEASE_FILENAME).source_sha256)
                self.assertEqual(installed.previous_source_sha256, previous.source_sha256)
                self.assertFalse((node / "old.py").exists())
                self.assertFalse((node / "independent.py").exists())
                self.assertEqual((node / ".env").read_text(), "LOCAL_VALUE=1\n")
                self.assertEqual((node / "untracked.txt").read_text(), "keep\n")
                self.assertEqual((node / "results/fixture.txt").read_text(), "synthetic result\n")
                self.assertEqual((node / ".venv").resolve(), venv)

    def test_changed_managed_and_unrelated_paths_refuse_writes(self) -> None:
        node = self.root / "node"
        self.command("install", node, self.bundle)
        (node / "old.py").write_text("local edit")
        with self.assertRaisesRegex(ValueError, "locally modified: old.py"):
            self.command("patch", node, self.patch, check=True)
        (node / "old.py").write_text("old_fixture = True\n")
        (node / "target.py").write_text("local collision")
        with self.assertRaisesRegex(ValueError, "unrelated local path: target.py"):
            self.command("patch", node, self.patch)
        self.assertEqual((node / "target.py").read_text(), "local collision")

    def test_dependency_update_and_follow_on_snapshot(self) -> None:
        updated = self.root / "dependency-update"
        self.write("requirements.lock", "fixture==2.0\n")
        with mock.patch.object(release, "collect_wheels", side_effect=lambda lock, folder, runtime: self.wheel(folder, "2.0")):
            release.build_patch(self.checkout, self.bundle, updated, True)
        self.write("target.py", "later_fixture = True\n")
        successor = self.root / "successor"
        release.build_patch(self.checkout, updated, successor, False)
        self.assertFalse((successor / "wheels").exists())
        node = self.root / "node"
        self.command("install", node, self.bundle)
        old_venv = (node / ".venv").resolve()
        with self.assertRaisesRegex(ValueError, "incompatible with the patch: client_lock_sha256"):
            self.command("patch", node, successor, check=True)
        self.command("patch", node, updated)
        venv = (node / ".venv").resolve()
        self.assertNotEqual(venv, old_venv)
        self.assertEqual((venv / "fixture-installed-version").read_text(), "fixture==2.0\n")
        self.command("patch", node, updated)
        self.command("patch", node, successor)
        self.assertEqual((node / ".venv").resolve(), venv)
        self.assertEqual(self.client_creations.call_count, 2)
        self.command("install", node, self.bundle)
        self.assertEqual((node / "requirements.lock").read_text(), "fixture==1.0\n")

    def test_interrupted_activation_recovers_source_and_physical_environment(self) -> None:
        node = self.root / "node"
        self.command("install", node, self.bundle)
        (node / ".venv").unlink()
        (node / ".venv").mkdir()
        (node / ".venv/legacy-fixture").write_text("keep")
        previous = source.Release.read(node / source.RECEIPT_FILENAME)
        originally_copy = release.copy_atomic

        def fail_runtime_publish(origin: Path, destination: Path) -> None:
            if destination == node / release.RUNTIME_ENV and origin.parent.name == "next":
                raise OSError("synthetic interruption")
            originally_copy(origin, destination)

        with (mock.patch.object(release, "copy_atomic", side_effect=fail_runtime_publish),
              mock.patch.object(release, "finish_recovery", side_effect=OSError("synthetic hard interruption"))):
            with self.assertRaisesRegex(OSError, "synthetic hard interruption"):
                self.command("install", node, self.second_bundle)
        self.assertTrue((node / source.TRANSACTION_FILENAME).exists())
        self.command("install", node, self.second_bundle, check=True)
        self.assertTrue((node / source.TRANSACTION_FILENAME).exists())
        self.command("install", node, self.second_bundle)
        self.assertFalse((node / source.TRANSACTION_FILENAME).exists())
        self.assertEqual(source.Release.read(node / source.RECEIPT_FILENAME).previous_source_sha256, previous.source_sha256)
        self.assertEqual(len(list((node / release.INSTALL_STATE).glob("transaction-*/.venv/legacy-fixture"))), 1)

    def test_register_after_legacy_delta(self) -> None:
        bundle_baseline = self.root / "legacy-checkout"
        bundle_baseline.mkdir()
        before = source.bundle_release(self.bundle, bundle_baseline)
        node = self.root / "node"
        shutil.copytree(bundle_baseline, node)
        source.write_receipt(node, before)
        legacy_patch = self.root / "legacy-patch"
        source.build_patch(self.checkout, self.bundle, legacy_patch)
        with mock.patch.object(source, "validate_environment"):
            source.apply_update(node, legacy_patch, False)
        current = source.Release.read(node / source.RECEIPT_FILENAME)
        self.command("register", node, self.bundle, check=True)
        self.assertNotIn("cluster_runtime", source.read_mapping(node / source.RECEIPT_FILENAME))
        self.command("register", node, self.bundle)
        self.assertIn("cluster_runtime", source.read_mapping(node / source.RECEIPT_FILENAME))
        self.assertEqual(source.Release.read(node / source.RECEIPT_FILENAME).source_sha256, current.source_sha256)


if __name__ == "__main__":
    unittest.main()
