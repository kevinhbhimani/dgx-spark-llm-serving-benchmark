import hashlib
import json
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bench import provenance
from bench.config import ExperimentConfig
from bench.monitors import VLLMMetricsScraper, WorkerPowerSampler
from bench.release_contracts import serving_policy_fingerprint
from bench.run_benchmark import (
    _atomic_write,
    _capture_client_environment,
    _experiment_fingerprint,
    _load_serving_policy,
    _model_slug,
    _validate_result_quality,
    client_environment,
    client_environment_fingerprint,
    config_file_fingerprint,
    deployment_fingerprint,
)


class ConfigurationReadinessTests(unittest.TestCase):
    def test_trace_bytes_are_resolved_hashed_and_fingerprinted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = root / "trace.jsonl"
            trace.write_text('{"input_len": 4, "output_len": 2}\n')
            config = root / "experiment.yaml"
            config.write_text("trace_path: trace.jsonl\n")

            cfg = ExperimentConfig.from_yaml(str(config))
            first = config_file_fingerprint(str(config))
            self.assertEqual(cfg.trace_path, str(trace.resolve()))
            self.assertEqual(
                cfg.trace_sha256, hashlib.sha256(trace.read_bytes()).hexdigest()
            )

            trace.write_text('{"input_len": 8, "output_len": 2}\n')
            second = config_file_fingerprint(str(config))
            self.assertNotEqual(first, second)

    def test_api_key_is_redacted_and_not_part_of_config_identity(self):
        first = ExperimentConfig(api_key="secret-one").to_dict()
        second = ExperimentConfig(api_key="secret-two").to_dict()
        self.assertEqual(first["api_key"], "<redacted>")
        self.assertEqual(first, second)

    def test_nonfinite_slos_and_invalid_power_interval_fail(self):
        for values in (
            {"ttft_slo_s": math.nan},
            {"itl_slo_s": 0.0},
            {"itl_slo_s": 0.2, "itl_slo_s2": 0.1},
            {"power_interval_ms": 0},
            {"power_backend": "sysfs", "power_sysfs_path": ""},
        ):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    ExperimentConfig(**values).validate()

    def test_output_labels_accept_only_safe_filename_components(self):
        ExperimentConfig(config_label="TP2.run-1", model_label="Model_8B").validate()
        ExperimentConfig(config_label="single", model_label="").validate()
        for values in (
            {"config_label": ""},
            {"config_label": "../tp2"},
            {"config_label": "tp2/run"},
            {"model_label": "two words"},
            {"model_label": ".hidden"},
            {"model_label": "mödél"},
        ):
            with self.subTest(values=values):
                with self.assertRaisesRegex(ValueError, "must match"):
                    ExperimentConfig(**values).validate()

    def test_derived_model_slug_is_safe_for_artifact_names(self):
        self.assertEqual(_model_slug("org/.Model Name/模型 8B"), "8b")

    def test_experiment_fingerprint_ignores_per_launch_bookkeeping(self):
        info = {
            "vllm_version": "1.0",
            "max_model_len": 8704,
            "gpu_blocks": 100,
            "total_kv_tokens": 1600,
            "gpu_memory_utilization": 0.8,
            "enable_prefix_caching": False,
        }
        first = ExperimentConfig(
            server_log="results/server_first.log",
            repeat_id=1,
            repeat_count=1,
            deployment_fingerprint="1" * 64,
        ).to_dict()
        resumed = dict(first)
        resumed.update({
            "server_log": "results/server_after_restart.log",
            "repeat_id": 3,
            "repeat_count": 3,
            "deployment_fingerprint": "2" * 64,
        })

        first_hash = _experiment_fingerprint(first, "a" * 64)
        resumed_hash = _experiment_fingerprint(resumed, "a" * 64)
        self.assertEqual(first_hash, resumed_hash)

        # A restart re-profiles memory and lands on a different KV capacity.
        # That is live state, not measurement identity: deployment_fingerprint
        # records it, and a repeat collected on the new launch stays the same
        # experiment.
        relaunched = dict(info, gpu_blocks=101, total_kv_tokens=1616)
        self.assertNotEqual(
            deployment_fingerprint("serving", info),
            deployment_fingerprint("serving", relaunched),
        )

        resumed["measure_s"] = first["measure_s"] + 1
        self.assertNotEqual(
            first_hash,
            _experiment_fingerprint(resumed, "a" * 64),
        )


class ClientEnvironmentTests(unittest.TestCase):
    def test_distribution_names_use_shared_normalization(self):
        distribution = SimpleNamespace(
            metadata={"Name": "Foo_Bar"}, version="2.0"
        )
        with mock.patch(
            "bench.provenance.importlib.metadata.distributions",
            return_value=[distribution],
        ), mock.patch(
            "bench.provenance.importlib.metadata.version", return_value="1.0"
        ):
            environment = client_environment()
        self.assertEqual(environment["installed_distributions"], ["foo-bar==2.0"])

    def test_snapshot_is_captured_once_and_that_exact_object_is_hashed(self):
        environment = {
            "python_version": "3.12.3",
            "installed_distributions": ["example==1.0"],
        }
        expected = hashlib.sha256(
            json.dumps(
                environment,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        ).hexdigest()
        with mock.patch(
            "bench.run_benchmark.client_environment", return_value=environment
        ) as capture:
            snapshot, fingerprint = _capture_client_environment()

        capture.assert_called_once_with()
        self.assertIs(snapshot, environment)
        self.assertEqual(fingerprint, expected)

    def test_public_fingerprint_api_remains_available(self):
        environment = {"python_version": "3.12.3"}
        expected = hashlib.sha256(
            json.dumps(
                environment,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        ).hexdigest()
        with mock.patch(
            "bench.run_benchmark.client_environment", return_value=environment
        ) as capture:
            self.assertEqual(client_environment_fingerprint(), expected)
        capture.assert_called_once_with()


class SourceFingerprintTests(unittest.TestCase):
    def test_new_contract_modules_change_the_source_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "bench"
            scripts = root / "scripts"
            bench.mkdir()
            scripts.mkdir()
            sources = (
                bench / "release_contracts.py",
                scripts / "contracts/dependency_lock.py",
                scripts / "campaign/plan.py",
                scripts / "campaign/manifest.py",
            )
            for source in sources:
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("before\n")
            with mock.patch.object(
                provenance, "__file__", str(bench / "provenance.py")
            ):
                for source in sources:
                    before = provenance.source_fingerprint()
                    source.write_text("after\n")
                    self.assertNotEqual(before, provenance.source_fingerprint())


class ResultQualityTests(unittest.TestCase):
    @staticmethod
    def summary(*, completed=20, failed=0, tokens=100):
        return {
            "requests_started": completed + failed,
            "requests_completed": completed,
            "requests_failed": failed,
            "total_output_tokens": tokens,
        }

    def test_release_policy_rejects_any_request_failure(self):
        cfg = ExperimentConfig(
            require_zero_request_failures=True,
            min_successful_requests=20,
        )
        with self.assertRaisesRegex(RuntimeError, "failed request"):
            _validate_result_quality(self.summary(failed=1), cfg)

    def test_release_policy_rejects_low_n_and_zero_tokens(self):
        cfg = ExperimentConfig(
            require_zero_request_failures=True,
            min_successful_requests=20,
        )
        with self.assertRaisesRegex(RuntimeError, "fewer"):
            _validate_result_quality(self.summary(completed=19), cfg)
        with self.assertRaisesRegex(RuntimeError, "no output tokens"):
            _validate_result_quality(self.summary(tokens=0), cfg)

    def test_exploratory_policy_retains_failures_but_not_bad_accounting(self):
        cfg = ExperimentConfig(require_zero_request_failures=False)
        _validate_result_quality(self.summary(completed=0, failed=2, tokens=0), cfg)
        bad = self.summary()
        bad["requests_started"] += 1
        with self.assertRaisesRegex(RuntimeError, "accounting mismatch"):
            _validate_result_quality(bad, cfg)


class MonitorIdentityTests(unittest.TestCase):
    def test_worker_identity_line_is_recorded_separately_from_power(self):
        sampler = WorkerPowerSampler("container", "10.0.0.2")
        self.assertTrue(sampler._consume_line("IDENTITY 10.0.0.2 node-abc"))
        self.assertEqual(sampler.identity_ip, "10.0.0.2")
        self.assertEqual(sampler.identity_node_id, "node-abc")
        self.assertEqual(sampler.sample_count(), 0)

    def test_metric_summary_exposes_ambiguous_label_series(self):
        scraper = VLLMMetricsScraper("http://unused")
        scraper._parse(
            'vllm:num_requests_running{engine="0"} 1\n'
            'vllm:num_requests_running{engine="1"} 2\n',
            1.0,
        )
        summary = scraper.summary(0.0, 2.0)
        self.assertEqual(
            summary["vllm:num_requests_running"]["series_count"], 2
        )


class AtomicArtifactTests(unittest.TestCase):
    def test_atomic_write_replaces_complete_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "artifact.json"
            _atomic_write(str(path), json.dumps({"old": True}).encode())
            _atomic_write(str(path), json.dumps({"new": True}).encode())
            self.assertEqual(json.loads(path.read_text()), {"new": True})
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])


class ServingPolicyTests(unittest.TestCase):
    @staticmethod
    def make_policy(max_num_seqs=None, flashinfer_autotune=None):
        runtime_facts = {
            "gpus": [{"gpu_name": "GB10", "power_limit_w": "N/A"}],
            "source": "host-nvidia-smi",
        }
        runtime_hash = hashlib.sha256(
            json.dumps(
                runtime_facts, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        policy = {
            "schema": "serving-v1",
            "config": "single",
            "image": "example/vllm@sha256:" + "a" * 64,
            "model": "example/model",
            "revision": "b" * 40,
            "tokenizer": "example/model",
            "tokenizer_revision": "b" * 40,
            "dtype": "auto",
            "quant": "",
            "max_model_len": "8704",
            "gpu_util": "0.8",
            "prefix_caching": "0",
            "generation_config": "vllm",
            "torchinductor_autograd_cache": "0",
            "hf_hub_offline": "1",
            "trust_remote_code": "",
            "ray_version": "2.48.0",
            "connectx_iface": "enp1s0f0np0",
            "nccl_ib_disable": "0",
            "head_ip": "10.10.10.1",
            "worker_ip": "10.10.10.2",
            "power_backend": "sysfs",
            "cluster_runtime": runtime_hash,
            "runtime_facts": runtime_facts,
            "runtime_facts_sha256": runtime_hash,
            "runtime_scope": "single-host",
        }
        legacy = "".join((
            f"schema={policy['schema']}\n",
            f"config={policy['config']}\n",
            f"image={policy['image']}\n",
            f"model={policy['model']}\nrevision={policy['revision']}\n",
            f"tokenizer={policy['tokenizer']}\n"
            f"tokenizer_revision={policy['tokenizer_revision']}\n",
            f"dtype={policy['dtype']}\nquant={policy['quant']}\n",
            f"max_model_len={policy['max_model_len']}\n"
            f"gpu_util={policy['gpu_util']}\n",
            f"prefix_caching={policy['prefix_caching']}\n"
            f"generation_config={policy['generation_config']}\n",
            "torchinductor_autograd_cache="
            f"{policy['torchinductor_autograd_cache']}\n"
            f"hf_hub_offline={policy['hf_hub_offline']}\n",
            f"trust_remote_code={policy['trust_remote_code']}\n"
            f"ray_version={policy['ray_version']}\n",
            f"connectx_iface={policy['connectx_iface']}\n"
            f"nccl_ib_disable={policy['nccl_ib_disable']}\n",
            f"head_ip={policy['head_ip']}\nworker_ip={policy['worker_ip']}\n"
            f"power_backend={policy['power_backend']}\n",
            f"cluster_runtime={runtime_hash}\n",
        ))
        if max_num_seqs is not None:
            policy["max_num_seqs"] = max_num_seqs
            legacy += f"max_num_seqs={max_num_seqs}\n"
        if flashinfer_autotune is not None:
            policy["flashinfer_autotune"] = flashinfer_autotune
            legacy += f"flashinfer_autotune={flashinfer_autotune}\n"
        policy["serving_fingerprint"] = hashlib.sha256(legacy.encode()).hexdigest()
        return policy

    def test_policy_is_hashed_and_cross_checked_before_measurement(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = self.make_policy()
            path = Path(tmp) / "serving_policy.json"
            encoded = (
                json.dumps(policy, indent=2, sort_keys=True) + "\n"
            ).encode()
            path.write_bytes(encoded)
            cfg = SimpleNamespace(
                require_provenance=True,
                out_dir=tmp,
                config_label="single",
                model=policy["model"],
                model_revision=policy["revision"],
                tokenizer=policy["tokenizer"],
                tokenizer_revision=policy["tokenizer_revision"],
                serving_fingerprint=policy["serving_fingerprint"],
                trust_remote_code=False,
            )

            loaded, artifact = _load_serving_policy(str(path), cfg)
            self.assertEqual(loaded, policy)
            self.assertEqual(artifact["path"], path.name)
            self.assertEqual(
                artifact["sha256"], hashlib.sha256(encoded).hexdigest()
            )

            policy["model"] = "tampered/model"
            path.write_text(json.dumps(policy))
            with self.assertRaisesRegex(RuntimeError, "reproduce"):
                _load_serving_policy(str(path), cfg)

    def test_topology_aware_policy_checks_per_node_runtime_interfaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = self.make_policy()
            policy.update(
                {
                    "schema": "serving-v2",
                    "config": "tp2",
                    "topology_sha256": "c" * 64,
                    "head_node_id": "spark_a",
                    "worker_node_id": "spark_b",
                    "connectx_iface": "cx0,cx1",
                    "head_cx_iface": "cx0,cx1",
                    "worker_cx_iface": "mlx0,mlx1",
                    "nccl_ib_hca": "roce0:1,roce1:1",
                    "nccl_ib_gid_index": "3",
                    "nccl_net_plugin": "",
                    "max_num_seqs": "",
                    "flashinfer_autotune": "0",
                    "runtime_scope": "dual-cluster",
                    "runtime_facts": [
                        {
                            "node_id": "spark_a",
                            "node_ip": policy["head_ip"],
                            "topology_sha256": "c" * 64,
                            "expected_interfaces": "cx0,cx1",
                            "runtime_env": {
                                "NCCL_SOCKET_IFNAME": "cx0,cx1",
                                "GLOO_SOCKET_IFNAME": "cx0,cx1",
                                "NCCL_IB_DISABLE": "0",
                                "NCCL_IB_HCA": "roce0:1,roce1:1",
                                "NCCL_IB_GID_INDEX": "3",
                                "NCCL_NET_PLUGIN": "",
                            },
                        },
                        {
                            "node_id": "spark_b",
                            "node_ip": policy["worker_ip"],
                            "topology_sha256": "c" * 64,
                            "expected_interfaces": "mlx0,mlx1",
                            "runtime_env": {
                                "NCCL_SOCKET_IFNAME": "mlx0,mlx1",
                                "GLOO_SOCKET_IFNAME": "mlx0,mlx1",
                                "NCCL_IB_DISABLE": "0",
                                "NCCL_IB_HCA": "mlx5_0:1,mlx5_1:1",
                                "NCCL_IB_GID_INDEX": "5",
                                "NCCL_NET_PLUGIN": "",
                            },
                        },
                    ],
                }
            )
            runtime_hash = hashlib.sha256(
                json.dumps(
                    policy["runtime_facts"],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            policy["cluster_runtime"] = runtime_hash
            policy["runtime_facts_sha256"] = runtime_hash
            policy["serving_fingerprint"] = serving_policy_fingerprint(policy)
            path = Path(tmp) / "serving_policy.json"
            path.write_text(json.dumps(policy))
            config = ExperimentConfig(
                require_provenance=True,
                out_dir=tmp,
                config_label="tp2",
                model=policy["model"],
                model_revision=policy["revision"],
                tokenizer=policy["tokenizer"],
                tokenizer_revision=policy["tokenizer_revision"],
                serving_fingerprint=policy["serving_fingerprint"],
            )

            loaded_policy, _ = _load_serving_policy(str(path), config)
            self.assertEqual(loaded_policy, policy)

            def update_policy_hashes() -> None:
                runtime_hash = hashlib.sha256(
                    json.dumps(
                        policy["runtime_facts"],
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                policy["cluster_runtime"] = runtime_hash
                policy["runtime_facts_sha256"] = runtime_hash
                policy["serving_fingerprint"] = serving_policy_fingerprint(policy)
                path.write_text(json.dumps(policy))
                config.serving_fingerprint = policy["serving_fingerprint"]

            policy["runtime_facts"][1]["runtime_env"]["NCCL_IB_DISABLE"] = "1"
            update_policy_hashes()
            with self.assertRaisesRegex(RuntimeError, "shared policy"):
                _load_serving_policy(str(path), config)

            policy["runtime_facts"][1]["runtime_env"]["NCCL_IB_DISABLE"] = "0"
            policy["runtime_facts"][1]["expected_interfaces"] = "cx0,cx1"
            policy["runtime_facts"][1]["runtime_env"]["NCCL_SOCKET_IFNAME"] = "cx0,cx1"
            policy["runtime_facts"][1]["runtime_env"]["GLOO_SOCKET_IFNAME"] = "cx0,cx1"
            update_policy_hashes()
            with self.assertRaisesRegex(RuntimeError, "interfaces do not match"):
                _load_serving_policy(str(path), config)

    def test_single_topology_policy_binds_runtime_to_selected_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = self.make_policy()
            policy.update(
                {
                    "schema": "serving-v2",
                    "topology_sha256": "d" * 64,
                    "head_node_id": "spark_a",
                    "worker_node_id": "spark_b",
                    "connectx_iface": "cx0,cx1",
                    "head_cx_iface": "cx0,cx1",
                    "worker_cx_iface": "mlx0,mlx1",
                    "nccl_ib_hca": "roce0:1,roce1:1",
                    "nccl_ib_gid_index": "3",
                    "nccl_net_plugin": "",
                    "max_num_seqs": "",
                    "flashinfer_autotune": "0",
                    "runtime_facts": {
                        **policy["runtime_facts"],
                        "node_id": "spark_a",
                        "node_ip": policy["head_ip"],
                        "topology_sha256": "d" * 64,
                        "expected_interfaces": "cx0,cx1",
                        "runtime_env": {
                            "NCCL_SOCKET_IFNAME": "cx0,cx1",
                            "GLOO_SOCKET_IFNAME": "cx0,cx1",
                            "NCCL_IB_DISABLE": "0",
                            "NCCL_IB_HCA": "roce0:1,roce1:1",
                            "NCCL_IB_GID_INDEX": "3",
                            "NCCL_NET_PLUGIN": "",
                        },
                    },
                }
            )
            runtime_hash = hashlib.sha256(
                json.dumps(
                    policy["runtime_facts"],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            policy["cluster_runtime"] = runtime_hash
            policy["runtime_facts_sha256"] = runtime_hash
            policy["serving_fingerprint"] = serving_policy_fingerprint(policy)
            path = Path(tmp) / "serving_policy.json"
            path.write_text(json.dumps(policy))
            config = ExperimentConfig(
                require_provenance=True,
                out_dir=tmp,
                config_label="single",
                model=policy["model"],
                model_revision=policy["revision"],
                tokenizer=policy["tokenizer"],
                tokenizer_revision=policy["tokenizer_revision"],
                serving_fingerprint=policy["serving_fingerprint"],
            )

            loaded_policy, _ = _load_serving_policy(str(path), config)
            self.assertEqual(loaded_policy, policy)

    def test_ray_policy_validates_node_identity_and_image_contents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            policy = self.make_policy()
            head_ip = "192.0.2.10"
            policy.update({
                "schema": "serving-v4",
                "config": "tp2pp2",
                "connectx_iface": "",
                "head_ip": head_ip,
                "nccl_ib_hca": "",
                "nccl_ib_gid_index": "",
                "nccl_net_plugin": "",
                "max_num_seqs": "",
                "flashinfer_autotune": "0",
                "runtime_scope": "ray-cluster",
                "runtime_facts": [
                    {
                        "node_id": f"node-{index}",
                        "node_ip": address,
                        "declared_image": policy["image"],
                        "ray": policy["ray_version"],
                        "runtime_env": {
                            "NCCL_SOCKET_IFNAME": "",
                            "NCCL_IB_DISABLE": policy["nccl_ib_disable"],
                            "NCCL_IB_HCA": "",
                            "NCCL_IB_GID_INDEX": "",
                            "NCCL_NET_PLUGIN": "",
                        },
                    }
                    for index, address in enumerate(
                        (head_ip, "192.0.2.11", "192.0.2.12", "192.0.2.13")
                    )
                ],
            })
            path = Path(temporary) / "serving_policy.json"
            config = ExperimentConfig(
                require_provenance=True, out_dir=temporary, config_label="tp2pp2",
                model=policy["model"], model_revision=policy["revision"],
                tokenizer=policy["tokenizer"], tokenizer_revision=policy["tokenizer_revision"],
            )

            def save_policy() -> None:
                digest = hashlib.sha256(json.dumps(
                    policy["runtime_facts"], sort_keys=True, separators=(",", ":"),
                ).encode()).hexdigest()
                policy.update(cluster_runtime=digest, runtime_facts_sha256=digest)
                policy["serving_fingerprint"] = serving_policy_fingerprint(policy)
                config.serving_fingerprint = policy["serving_fingerprint"]
                path.write_text(json.dumps(policy), encoding="utf-8")

            save_policy()
            self.assertEqual(_load_serving_policy(str(path), config)[0], policy)
            config_digest = "sha256:" + "a" * 64
            manifest_digest = "sha256:" + "b" * 64
            image_runtime_digest = "sha256:" + "c" * 64
            policy["image"] = config_digest
            for node in policy["runtime_facts"]:
                node.update(declared_image=manifest_digest, image_runtime_digest=image_runtime_digest)
            policy["runtime_facts"][0]["declared_image"] = config_digest
            save_policy()
            self.assertEqual(_load_serving_policy(str(path), config)[0], policy)
            policy["runtime_facts"][3]["image_runtime_digest"] = "sha256:" + "d" * 64
            save_policy()
            with self.assertRaisesRegex(RuntimeError, "runtime policy differs"):
                _load_serving_policy(str(path), config)
            policy["runtime_facts"][3]["image_runtime_digest"] = image_runtime_digest
            policy["runtime_facts"][3]["node_ip"] = head_ip
            save_policy()
            with self.assertRaisesRegex(RuntimeError, "distinct Ray node_ip"):
                _load_serving_policy(str(path), config)
            policy["runtime_facts"].pop()
            save_policy()
            with self.assertRaisesRegex(RuntimeError, "requires 4 Ray GPU node records"):
                _load_serving_policy(str(path), config)

    def test_release_policy_file_is_mandatory(self):
        cfg = SimpleNamespace(require_provenance=True)
        with self.assertRaisesRegex(RuntimeError, "requires"):
            _load_serving_policy(None, cfg)

    def test_scheduler_capacity_is_part_of_optional_launch_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = self.make_policy(max_num_seqs="4")
            path = Path(tmp) / "serving_policy.json"
            path.write_text(json.dumps(policy))
            cfg = ExperimentConfig(
                require_provenance=True, out_dir=tmp,
                config_label=policy["config"], model=policy["model"],
                model_revision=policy["revision"], tokenizer=policy["tokenizer"],
                tokenizer_revision=policy["tokenizer_revision"],
                serving_fingerprint=policy["serving_fingerprint"],
            )
            loaded, _ = _load_serving_policy(str(path), cfg)
            self.assertEqual(loaded["max_num_seqs"], "4")
            self.assertNotEqual(policy["serving_fingerprint"],
                                self.make_policy()["serving_fingerprint"])

            policy["max_num_seqs"] = "8"
            path.write_text(json.dumps(policy))
            with self.assertRaisesRegex(RuntimeError, "reproduce"):
                _load_serving_policy(str(path), cfg)

            for value in (0, False, None, "0", "-1", "1.5"):
                with self.subTest(value=value):
                    policy["max_num_seqs"] = value
                    path.write_text(json.dumps(policy))
                    with self.assertRaisesRegex(RuntimeError, "max_num_seqs"):
                        _load_serving_policy(str(path), cfg)

    def test_disabled_flashinfer_autotune_is_part_of_launch_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = self.make_policy(max_num_seqs="4", flashinfer_autotune="0")
            path = Path(tmp) / "serving_policy.json"
            path.write_text(json.dumps(policy))
            cfg = ExperimentConfig(
                require_provenance=True, out_dir=tmp,
                config_label=policy["config"], model=policy["model"],
                model_revision=policy["revision"], tokenizer=policy["tokenizer"],
                tokenizer_revision=policy["tokenizer_revision"],
                serving_fingerprint=policy["serving_fingerprint"],
            )
            loaded, _ = _load_serving_policy(str(path), cfg)
            self.assertEqual(loaded["flashinfer_autotune"], "0")
            # Autotune left at vLLM's default keeps the field, and therefore
            # the earlier fingerprint, out of the policy.
            self.assertNotEqual(
                policy["serving_fingerprint"],
                self.make_policy(max_num_seqs="4")["serving_fingerprint"],
            )

            del policy["flashinfer_autotune"]
            path.write_text(json.dumps(policy))
            with self.assertRaisesRegex(RuntimeError, "reproduce"):
                _load_serving_policy(str(path), cfg)

            for value in ("1", 0, False, None, "off"):
                with self.subTest(value=value):
                    policy["flashinfer_autotune"] = value
                    path.write_text(json.dumps(policy))
                    with self.assertRaisesRegex(RuntimeError, "flashinfer_autotune"):
                        _load_serving_policy(str(path), cfg)


if __name__ == "__main__":
    unittest.main()
