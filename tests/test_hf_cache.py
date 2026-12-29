from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bench import server_info
from bench.hf_cache import configure_hf_cache
from scripts import cache_snapshot


class HubCacheTests(unittest.TestCase):
    def test_hf_cache_root_sets_one_hub_and_modules_path(
        self: HubCacheTests,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            environment = {
                "HF_CACHE": temporary,
                "HF_HOME": "/ignored/home",
                "HF_HUB_CACHE": "/ignored/hub",
                "HF_MODULES_CACHE": "/ignored/modules",
                "HF_HUB_OFFLINE": "0",
                "TRANSFORMERS_OFFLINE": "0",
            }

            hub_cache = configure_hf_cache(environment)

            self.assertEqual(environment["HF_HOME"], temporary)
            self.assertEqual(environment["HF_HUB_CACHE"],
                             str(Path(temporary) / "hub"))
            self.assertEqual(environment["HF_MODULES_CACHE"],
                             str(Path(temporary) / "modules"))
            self.assertEqual(hub_cache, Path(temporary) / "hub")
            self.assertEqual(environment["HF_HUB_OFFLINE"], "1")
            self.assertEqual(environment["TRANSFORMERS_OFFLINE"], "1")

    def test_unwritable_hub_cache_fails_without_selecting_a_fallback(
        self: HubCacheTests,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            environment = {"HF_CACHE": temporary}
            with mock.patch(
                "bench.hf_cache.tempfile.TemporaryDirectory",
                side_effect=PermissionError("denied"),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "HF cache create/read/delete failed"
                ):
                    configure_hf_cache(environment)

            self.assertEqual(environment["HF_HUB_CACHE"],
                             str(Path(temporary) / "hub"))

    def test_checkpoint_estimates_use_only_the_pinned_local_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary)
            (snapshot / "model.safetensors").write_bytes(b"synthetic weights")
            resolve_snapshot = mock.Mock(return_value=temporary)
            hub = SimpleNamespace(snapshot_download=resolve_snapshot)
            from_pretrained = mock.Mock(return_value=SimpleNamespace(
                num_hidden_layers=1, num_attention_heads=2, hidden_size=4,
            ))
            transformers = SimpleNamespace(AutoConfig=SimpleNamespace(from_pretrained=from_pretrained))
            with (
                mock.patch.dict(sys.modules, {"huggingface_hub": hub, "transformers": transformers}),
                mock.patch.object(server_info, "_server_version", return_value=None),
                mock.patch.object(server_info, "_max_model_len", return_value=None),
                mock.patch.object(server_info, "_cache_config", return_value={"gpu_blocks": 2, "block_size": 16}),
            ):
                info = server_info.collect("http://server", "org/model", revision="a" * 40)
            resolve_snapshot.assert_called_once_with("org/model", revision="a" * 40, local_files_only=True)
            from_pretrained.assert_called_once_with(snapshot, trust_remote_code=False, local_files_only=True)
            self.assertEqual(info["weight_gb"], len(b"synthetic weights") / 1024 ** 3)
            self.assertEqual(info["kv_cache_gb"], 512 / 1024 ** 3)


class SnapshotStagingTests(unittest.TestCase):
    repo = "org/model"
    revision = "a" * 40
    repository = Path("models--org--model")
    snapshot = repository / "snapshots" / revision

    def test_staging_preserves_blob_links_and_reuses_local_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "archive"
            cache = Path(temporary) / "cache"
            weights = self.snapshot / "model.safetensors"
            blob = Path("blobs") / "model-blob"
            repo_blob = self.repository / blob
            (archive / self.snapshot).mkdir(parents=True)
            (archive / blob.parent).mkdir()
            (archive / repo_blob.parent).mkdir()
            (archive / blob).write_bytes(b"synthetic weights")
            (archive / repo_blob).symlink_to("../../blobs/model-blob")
            (archive / weights).symlink_to("../../blobs/model-blob")
            (archive / self.snapshot / "config.json").write_text("{}", encoding="utf-8")
            cache.mkdir()

            with mock.patch.dict("os.environ", {"MIRROR_MARGIN_GB": "0"}):
                cache_snapshot.stage_snapshot(str(archive), str(cache), self.repo, self.revision)
            self.assertEqual((cache / weights).read_bytes(), b"synthetic weights")
            self.assertTrue((cache / weights).is_symlink())
            self.assertTrue((cache / repo_blob).is_symlink())
            self.assertEqual(
                cache_snapshot.snapshot_manifest(str(cache), self.repo, self.revision),
                cache_snapshot.snapshot_manifest(str(archive), self.repo, self.revision),
            )
            with mock.patch.object(cache_snapshot.shutil, "copyfile") as copy:
                cache_snapshot.stage_snapshot(str(archive), str(cache), self.repo, self.revision)
                copy.assert_not_called()

    def test_snapshot_manifest_rejects_incomplete_blob_used_by_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            hub = Path(temporary)
            snapshot = hub / self.snapshot
            blob = hub / self.repository / "blobs" / "weights.incomplete"
            snapshot.mkdir(parents=True)
            blob.parent.mkdir(parents=True)
            blob.write_bytes(b"partial weights")
            (snapshot / "model.safetensors").symlink_to("../../blobs/weights.incomplete")

            with self.assertRaisesRegex(RuntimeError, "references an incomplete cache file"):
                cache_snapshot.snapshot_manifest(str(hub), self.repo, self.revision)

    def test_insufficient_space_leaves_existing_cache_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "archive"
            cache = Path(temporary) / "cache"
            weights = self.snapshot / "model.safetensors"
            (archive / self.snapshot).mkdir(parents=True)
            (archive / weights).write_bytes(b"synthetic weights")
            (cache / self.snapshot).mkdir(parents=True)
            (cache / weights).write_bytes(b"partial")

            with mock.patch.object(
                cache_snapshot.shutil, "disk_usage",
                return_value=SimpleNamespace(free=0),
            ):
                with self.assertRaisesRegex(OSError, "GiB reserve"):
                    cache_snapshot.stage_snapshot(str(archive), str(cache), self.repo, self.revision)
            self.assertEqual((cache / weights).read_bytes(), b"partial")

    def test_archive_only_ignores_incomplete_blobs_outside_pinned_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "archive"
            (archive / self.snapshot).mkdir(parents=True)
            (archive / self.snapshot / "model.safetensors").write_bytes(b"synthetic weights")
            unrelated_partial = archive / self.repository / "blobs" / "old.incomplete"
            unrelated_partial.parent.mkdir(parents=True)
            unrelated_partial.write_bytes(b"partial older download")
            resolve_snapshot = mock.Mock(return_value=str(archive / self.snapshot))
            hub = SimpleNamespace(snapshot_download=resolve_snapshot)
            with (
                mock.patch.dict(sys.modules, {"huggingface_hub": hub}),
                mock.patch.object(cache_snapshot, "stage_snapshot") as stage,
            ):
                status = cache_snapshot.main([str(archive), "", self.repo, self.revision, "model"])

            self.assertEqual(status, 0)
            stage.assert_not_called()
            resolve_snapshot.assert_called_once_with(
                self.repo, revision=self.revision, cache_dir=str(archive), local_files_only=True,
            )

    def test_staging_omits_unreferenced_incomplete_blobs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "archive"
            cache = Path(temporary) / "cache"
            snapshot = archive / self.snapshot
            snapshot.mkdir(parents=True)
            (snapshot / "model.safetensors").write_bytes(b"synthetic weights")
            partial = archive / self.repository / "blobs" / "old.incomplete"
            partial.parent.mkdir(parents=True)
            partial.write_bytes(b"partial older download")
            cache.mkdir()

            with mock.patch.dict("os.environ", {"MIRROR_MARGIN_GB": "0"}):
                cache_snapshot.stage_snapshot(str(archive), str(cache), self.repo, self.revision)

            self.assertEqual(
                (cache / self.snapshot / "model.safetensors").read_bytes(),
                b"synthetic weights",
            )
            self.assertFalse((cache / self.repository / "blobs" / "old.incomplete").exists())


if __name__ == "__main__":
    unittest.main()
