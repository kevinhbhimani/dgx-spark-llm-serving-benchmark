from __future__ import annotations

import importlib.util
from collections.abc import Callable
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import ModuleType, SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_cluster_cache_check() -> ModuleType:
    module_path = ROOT / "scripts" / "cluster_cache_check.py"
    specification = importlib.util.spec_from_file_location("cluster_cache_check", module_path)
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


class ClusterCacheCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.helper = load_cluster_cache_check()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.hub = Path(self.temporary.name)
        self.repo = "org/model"
        self.revision = "a" * 40
        self.snapshot = self.hub / "models--org--model" / "snapshots" / self.revision
        self.snapshot.mkdir(parents=True)
        (self.snapshot / "model.safetensors").write_bytes(b"complete model weights")

    def mock_snapshot_download(self) -> ModuleType:
        hub_library = ModuleType("huggingface_hub")
        hub_library.snapshot_download = mock.Mock(return_value=str(self.snapshot))
        return hub_library

    def test_unreferenced_incomplete_blob_does_not_block_selected_snapshot(self) -> None:
        partial = self.hub / "models--org--model" / "blobs" / "old.incomplete"
        partial.parent.mkdir(parents=True)
        partial.write_bytes(b"unfinished older download")

        with mock.patch.dict(sys.modules, {"huggingface_hub": self.mock_snapshot_download()}):
            self.helper.validate_snapshot(self.repo, self.revision, True)

    def test_selected_snapshot_link_to_incomplete_blob_fails(self) -> None:
        blob = self.hub / "models--org--model" / "blobs" / "weights.incomplete"
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"partial weights")
        weight = self.snapshot / "model.safetensors"
        weight.unlink()
        weight.symlink_to("../../blobs/weights.incomplete")

        with mock.patch.dict(sys.modules, {"huggingface_hub": self.mock_snapshot_download()}):
            with self.assertRaisesRegex(RuntimeError, "incomplete snapshot file"):
                self.helper.validate_snapshot(self.repo, self.revision, True)

    def test_missing_indexed_weight_still_fails(self) -> None:
        (self.snapshot / "model.safetensors").unlink()
        (self.snapshot / "weights.safetensors.index.json").write_text(
            json.dumps({"weight_map": {"layer": "missing.safetensors"}}),
            encoding="utf-8",
        )

        with mock.patch.dict(sys.modules, {"huggingface_hub": self.mock_snapshot_download()}):
            with self.assertRaisesRegex(RuntimeError, r"missing=\['missing.safetensors'\]"):
                self.helper.validate_snapshot(self.repo, self.revision, True)

    def test_main_checks_pinned_snapshot_on_each_expected_ray_gpu_node(self) -> None:
        remote_calls: list[tuple[str, str, str, str, str]] = []
        ray = ModuleType("ray")
        ray.init = mock.Mock()
        ray.nodes = mock.Mock(return_value=[
            {"NodeManagerAddress": "10.65.0.129", "Alive": True, "Resources": {"GPU": 1}},
            {"NodeManagerAddress": "10.65.0.130", "Alive": True, "Resources": {"GPU": 1}},
        ])
        def get_remote_result(result: str, timeout: int) -> str:
            return result

        ray.get = mock.Mock(side_effect=get_remote_result)

        def remote(
            *, num_cpus: int, resources: dict[str, float]
        ) -> Callable[[Callable[[str, str, str, str], str]], SimpleNamespace]:
            def decorate(
                function: Callable[[str, str, str, str], str]
            ) -> SimpleNamespace:
                node_ip = next(iter(resources)).removeprefix("node:")

                def run_remote(
                    model: str,
                    revision: str,
                    tokenizer: str,
                    tokenizer_revision: str,
                ) -> str:
                    remote_calls.append((node_ip, model, revision, tokenizer, tokenizer_revision))
                    return function(model, revision, tokenizer, tokenizer_revision)

                return SimpleNamespace(remote=run_remote)

            return decorate

        ray.remote = remote
        environment = {
            "EXPECTED_RAY_IPS": "10.65.0.129 10.65.0.130",
            "MODEL": self.repo,
            "REVISION": self.revision,
            "TOKENIZER": "",
            "TOKENIZER_REVISION": "",
        }
        with (
            mock.patch.dict(sys.modules, {
                "ray": ray,
                "huggingface_hub": self.mock_snapshot_download(),
            }),
            mock.patch.dict("os.environ", environment),
            mock.patch("builtins.print") as output,
        ):
            self.helper.main()

        ray.init.assert_called_once_with(address="auto", log_to_driver=False)
        self.assertEqual(remote_calls, [
            (ip, self.repo, self.revision, "", "")
            for ip in ("10.65.0.129", "10.65.0.130")
        ])
        self.assertEqual(output.call_count, 2)


if __name__ == "__main__":
    unittest.main()
