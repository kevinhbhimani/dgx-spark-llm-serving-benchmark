from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bench import server_info
from bench.hf_cache import configure_hf_cache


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


if __name__ == "__main__":
    unittest.main()
