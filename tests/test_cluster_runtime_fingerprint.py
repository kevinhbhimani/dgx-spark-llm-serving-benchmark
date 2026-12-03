from __future__ import annotations

from collections.abc import Callable
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

from scripts.cluster_setup_differences import SETUP_DIFFERENCE_PREFIX


ROOT = Path(__file__).resolve().parents[1]
RuntimeCollector = Callable[[str, str], dict[str, object]]


class ClusterRuntimeFingerprintTests(unittest.TestCase):
    def collect_runtime(
        self, expected_mode: str, container_modes: tuple[str, ...],
        expected_image: str = "test-image",
        container_images: tuple[str, ...] = (),
        *,
        expected_count: int | None = None,
        driver_address: str = "192.0.2.10",
        image_runtime_digests: tuple[str, ...] = (),
        node_facts: tuple[dict[str, object], ...] = (),
        host_platforms: tuple[str, ...] = (),
        diagnostics: io.StringIO | None = None,
        probe_error: Exception | None = None,
    ) -> str:
        head_address = "192.0.2.10"
        node_addresses = [head_address, *(f"192.0.2.{index}" for index in range(1, len(container_modes)))]
        node_identifiers = {address: f"node-{index}" for index, address in enumerate(node_addresses)}
        images = container_images or (expected_image,) * len(node_addresses)
        ray = mock.Mock()
        ray.nodes.return_value = [
            {"NodeManagerAddress": "192.0.2.50", "Alive": False, "Resources": {"GPU": 1}},
            {"NodeManagerAddress": "192.0.2.51", "Alive": True, "Resources": {"CPU": 1}},
        ] + [
            {
                "NodeManagerAddress": address, "NodeID": node_identifiers[address], "Alive": True,
                "Resources": {"GPU": 1, "node:__internal_head__": 1} if address == head_address else {"GPU": 1},
            }
            for address in reversed(node_addresses)
        ]
        ray.get.side_effect = probe_error or (lambda references, timeout: references)
        ray.exceptions.GetTimeoutError = TimeoutError
        ray.util.get_node_ip_address.return_value = driver_address

        def decorate(collector: RuntimeCollector) -> mock.Mock:
            def collect(address: str, identifier: str) -> dict[str, object]:
                index = node_addresses.index(address)
                with mock.patch.dict(os.environ, {
                    "NCCL_IB_DISABLE": container_modes[index],
                    "HF_HUB_OFFLINE": "1",
                    "TRANSFORMERS_OFFLINE": "1",
                    "NCCL_SOCKET_IFNAME": f"cx{index}",
                    "GLOO_SOCKET_IFNAME": f"cx{index}",
                    "BENCH_VLLM_IMAGE": images[index],
                    "BENCH_VLLM_IMAGE_RUNTIME_DIGEST": image_runtime_digests[index] if image_runtime_digests else "",
                    "BENCH_RAY_VERSION": "test-version",
                    "BENCH_HOST_PLATFORM": host_platforms[index] if host_platforms else '{"kernel":"test-kernel"}',
                }), mock.patch.object(ray.util, "get_node_ip_address", return_value=address):
                    ray.get_runtime_context.return_value.get_node_id.return_value = identifier
                    row = collector(address, identifier)
                    if node_facts:
                        row.update(node_facts[index])
                    return row

            remote_collector = mock.Mock()
            remote_collector.options.return_value = remote_collector
            remote_collector.remote.side_effect = collect
            return remote_collector

        ray.remote.return_value = decorate
        arguments = [
            "cluster_runtime_fingerprint.py", expected_image, "test-version", expected_mode,
            str(len(node_addresses) if expected_count is None else expected_count),
        ]
        output = io.StringIO()
        synthetic_query = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="GB10,test-driver,100,12.1,2000,N/A,N/A\n",
        )
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.dict(sys.modules, {
                    "ray": ray,
                    "torch": SimpleNamespace(version=SimpleNamespace(cuda="test-cuda")),
                }), \
                mock.patch("sys.argv", arguments), \
                mock.patch("sys.stdout", output), \
                mock.patch("sys.stderr", diagnostics if diagnostics is not None else io.StringIO()), \
                mock.patch("subprocess.run", return_value=synthetic_query), \
                mock.patch("importlib.metadata.version", return_value="test-version"):
            runpy.run_path(str(ROOT / "scripts" / "cluster_runtime_fingerprint.py"))
        return output.getvalue()

    def test_local_image_ids_must_match_on_all_nodes(self) -> None:
        image_id = "sha256:" + "a" * 64
        rows: list[dict[str, object]] = json.loads(
            self.collect_runtime("1", ("1", "1", "1"), image_id)
        )
        self.assertEqual([row["declared_image"] for row in rows], [image_id] * 3)
        with self.assertRaisesRegex(SystemExit, "image mismatch"):
            self.collect_runtime(
                "1", ("1", "1", "1"), image_id, (image_id, image_id, "sha256:" + "b" * 64)
            )

    def test_accepts_different_local_ids_with_matching_image_contents(self) -> None:
        config_digest = "sha256:" + "a" * 64
        manifest_digest = "sha256:" + "b" * 64
        image_runtime_digest = "sha256:" + "c" * 64
        for head_image, worker_image in ((config_digest, manifest_digest), (manifest_digest, config_digest)):
            with self.subTest(head_image=head_image):
                rows: list[dict[str, object]] = json.loads(self.collect_runtime(
                    "1", ("1", "1"), head_image, (head_image, worker_image),
                    image_runtime_digests=(image_runtime_digest, image_runtime_digest),
                ))
                self.assertEqual([row["declared_image"] for row in rows], [head_image, worker_image])
                self.assertEqual([row["image_runtime_digest"] for row in rows], [image_runtime_digest] * 2)

    def test_rejects_different_image_contents_or_a_stale_head(self) -> None:
        config_digest = "sha256:" + "a" * 64
        manifest_digest = "sha256:" + "b" * 64
        image_runtime_digest = "sha256:" + "c" * 64
        for node_images, worker_runtime_digest in (
            ((config_digest, manifest_digest), "sha256:" + "d" * 64),
            ((config_digest, manifest_digest), ""),
            ((manifest_digest, config_digest), image_runtime_digest),
        ):
            with self.subTest(node_images=node_images, worker_runtime_digest=worker_runtime_digest), \
                    self.assertRaisesRegex(SystemExit, "image mismatch"):
                self.collect_runtime(
                    "1", ("1", "1"), config_digest, node_images,
                    image_runtime_digests=(image_runtime_digest, worker_runtime_digest),
                )

    def test_discovers_one_two_and_four_nodes_head_first(self) -> None:
        for node_count in (1, 2, 4):
            with self.subTest(node_count=node_count):
                rows = json.loads(self.collect_runtime("0", ("0",) * node_count))
                self.assertEqual(len(rows), node_count)
                self.assertEqual(rows[0]["node_ip"], "192.0.2.10")
                self.assertEqual([row["runtime_env"]["NCCL_SOCKET_IFNAME"] for row in rows],
                                 [f"cx{index}" for index in range(node_count)])

    def test_rejects_wrong_node_count_and_non_head_driver(self) -> None:
        with self.assertRaisesRegex(SystemExit, "requested 4 Ray GPU nodes, found 3"):
            self.collect_runtime("0", ("0", "0", "0"), expected_count=4)
        with self.assertRaisesRegex(SystemExit, "run the benchmark on the Ray head"):
            self.collect_runtime("0", ("0", "0"), driver_address="192.0.2.1")

    def test_rejects_mixed_requested_transports(self) -> None:
        with self.assertRaisesRegex(SystemExit, "unexpected NCCL_IB_DISABLE"):
            self.collect_runtime("0", ("0", "0", "1"))

    def test_platform_differences_warn_and_preserve_each_nodes_values(self) -> None:
        differences = {
            "gpu_name": "other-GPU", "compute_capability": "other-capability",
            "driver": "other-driver",
            "power_limit_w": "N/A", "max_graphics_clock_mhz": "1500",
            "application_graphics_clock_mhz": "1500",
            "default_application_graphics_clock_mhz": "1500",
        }
        diagnostics = io.StringIO()
        rows = json.loads(self.collect_runtime(
            "0", ("0", "0", "0"), node_facts=({}, {}, differences),
            diagnostics=diagnostics,
        ))
        for key, value in differences.items():
            with self.subTest(key=key):
                self.assertEqual(rows[2][key], value)
                self.assertNotEqual(rows[0][key], value)
                self.assertIn(f"for {key}:", diagnostics.getvalue())
                self.assertIn(value, diagnostics.getvalue())
        self.assertIn("192.0.2.2", diagnostics.getvalue())

    def test_firmware_kernel_and_docker_differences_are_logged(self) -> None:
        platforms = (
            {"kernel": "kernel-a",
             "firmware": {"board_vendor": "manufacturer-a", "bios_version": "firmware-a"},
             "rdma_firmware": {"device": "rdma-a"},
             "gpu_firmware": {"status": "ok", "stdout": "gpu-firmware-a"},
             "docker": {"server_version": "version-a", "storage_driver": "overlay2"}},
            {"kernel": "kernel-b",
             "firmware": {"board_vendor": "manufacturer-b", "bios_version": "firmware-b"},
             "rdma_firmware": {"device": "rdma-b"},
             "gpu_firmware": {"status": "ok", "stdout": "gpu-firmware-b"},
             "docker": {"server_version": "version-b", "storage_driver": "overlayfs"}},
        )
        diagnostics = io.StringIO()
        rows = json.loads(self.collect_runtime(
            "0", ("0", "0"), host_platforms=tuple(json.dumps(value) for value in platforms),
            diagnostics=diagnostics,
        ))
        self.assertEqual([row["host_platform"] for row in rows], list(platforms))
        self.assertIn('"severity":"warning"', diagnostics.getvalue())
        for platform_facts in platforms:
            self.assertIn(json.dumps(platform_facts, sort_keys=True, separators=(",", ":")),
                          diagnostics.getvalue())

    def test_matching_platforms_only_report_per_node_interface_settings(self) -> None:
        diagnostics = io.StringIO()
        self.collect_runtime("0", ("0", "0"), diagnostics=diagnostics)
        records = [json.loads(line.removeprefix(SETUP_DIFFERENCE_PREFIX))
                   for line in diagnostics.getvalue().splitlines()]
        self.assertEqual([record["field"] for record in records], ["runtime_env"])

    def test_all_blocking_differences_are_reported_before_exit(self) -> None:
        diagnostics = io.StringIO()
        with self.assertRaisesRegex(SystemExit, "mismatch"):
            self.collect_runtime(
                "0", ("0", "0"), diagnostics=diagnostics,
                node_facts=({}, {"python": "other-python", "torch": "other-torch",
                                 "pip_freeze_sha256": "changed", "pip_freeze": ["example==2"]}),
            )
        records = [json.loads(line.removeprefix(SETUP_DIFFERENCE_PREFIX))
                   for line in diagnostics.getvalue().splitlines()]
        errors = {record["field"]: record for record in records if record["severity"] == "error"}
        self.assertEqual(set(errors), {"python", "torch", "pip_freeze_sha256"})
        self.assertEqual(errors["pip_freeze_sha256"]["values_by_node"]["192.0.2.1"]["pip_freeze"],
                         ["example==2"])

    def test_unknown_platform_inventory_is_nonblocking_and_explicit(self) -> None:
        for inventory in ("", "null", "{}", "[]", "invalid JSON"):
            with self.subTest(inventory=inventory):
                diagnostics = io.StringIO()
                rows = json.loads(self.collect_runtime(
                    "0", ("0", "0"), host_platforms=(inventory, inventory),
                    diagnostics=diagnostics,
                ))
                self.assertEqual([row["host_platform"] for row in rows], [None, None])
                self.assertIn("unavailable inventory for host_platform", diagnostics.getvalue())

    def test_user_managed_runtime_differences_remain_blocking(self) -> None:
        differences: dict[str, object] = {
            "python": "other-python", "ray": "other-ray", "declared_ray": "other-ray",
            "vllm": "other-vllm", "torch": "other-torch", "cuda_runtime": "other-cuda",
            "pip_freeze_sha256": "different-packages",
            "shared_runtime_env": {"HF_HUB_OFFLINE": "0"},
        }
        for key, value in differences.items():
            with self.subTest(key=key), self.assertRaisesRegex(SystemExit, "mismatch"):
                self.collect_runtime("0", ("0", "0"), node_facts=({}, {key: value}))

    def test_ray_nodes_require_offline_settings(self) -> None:
        online_worker = {"runtime_env": {"NCCL_IB_DISABLE": "0", "HF_HUB_OFFLINE": "0"}}
        with self.assertRaisesRegex(SystemExit, "needs offline Hugging Face settings"):
            self.collect_runtime("0", ("0", "0"), node_facts=({}, online_worker))

    def test_platform_warnings_do_not_hide_dependency_failures(self) -> None:
        diagnostics = io.StringIO()
        with self.assertRaisesRegex(SystemExit, "mismatch for pip_freeze_sha256"):
            self.collect_runtime(
                "0", ("0", "0"), diagnostics=diagnostics,
                node_facts=({}, {"driver": "other-driver", "pip_freeze_sha256": "changed"}),
            )
        self.assertIn("for driver:", diagnostics.getvalue())

    def test_operational_probe_failure_exits_with_observed_evidence(self) -> None:
        with self.assertRaisesRegex(
            SystemExit, "cluster runtime probe failed: RuntimeError: synthetic CUDA initialization failure"
        ):
            self.collect_runtime(
                "0", ("0", "0"), probe_error=RuntimeError("synthetic CUDA initialization failure"),
            )

    def test_operational_probe_timeout_exits_with_deadline(self) -> None:
        with self.assertRaisesRegex(SystemExit, "timed out after 90s"):
            self.collect_runtime("0", ("0", "0"), probe_error=TimeoutError())


if __name__ == "__main__":
    unittest.main()
