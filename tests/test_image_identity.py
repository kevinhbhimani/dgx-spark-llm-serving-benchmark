from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import venv

from bench.config import ExperimentConfig
from bench.release_contracts import (
    SERVING_V2_FINGERPRINT_FIELDS,
    load_serving_policy,
    serving_policy_fingerprint,
)
from scripts.ray_image_fingerprint import runtime_fingerprint


ROOT = Path(__file__).resolve().parents[1]
LOCAL_IMAGE_ID = "sha256:" + "a" * 64
REPOSITORY_IMAGE_DIGEST = "registry.example/vllm@" + LOCAL_IMAGE_ID
MODEL_REVISION = "b" * 40
COMMAND_TIMEOUT_SECONDS = 15
INVALID_IMAGES = (
    "offline:latest",
    "sha256:" + "a" * 12,
    "sha256:" + "a" * 63,
    "sha256:" + "a" * 65,
    "sha256:" + "g" * 64,
    "@" + LOCAL_IMAGE_ID,
    LOCAL_IMAGE_ID + "\n",
)


def create_serving_policy(image: str) -> dict[str, object]:
    runtime_environment = {
        "NCCL_SOCKET_IFNAME": "cx0", "GLOO_SOCKET_IFNAME": "cx0",
        "NCCL_IB_DISABLE": "0", "NCCL_IB_HCA": "",
        "NCCL_IB_GID_INDEX": "", "NCCL_NET_PLUGIN": "",
    }
    runtime_facts: dict[str, object] = {
        "node_id": "head", "node_ip": "192.0.2.1",
        "topology_sha256": "c" * 64, "expected_interfaces": "cx0",
        "runtime_env": runtime_environment,
    }
    runtime_digest = hashlib.sha256(
        json.dumps(runtime_facts, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    policy: dict[str, object] = {field: "" for field in SERVING_V2_FINGERPRINT_FIELDS}
    policy.update({
        "schema": "serving-v2", "config": "single", "image": image,
        "model": "example/model", "revision": MODEL_REVISION,
        "tokenizer": "example/model", "tokenizer_revision": MODEL_REVISION,
        "head_node_id": "head", "worker_node_id": "worker",
        "head_ip": "192.0.2.1", "worker_ip": "192.0.2.2",
        "topology_sha256": "c" * 64, "connectx_iface": "cx0",
        "head_cx_iface": "cx0", "worker_cx_iface": "mlx0",
        "nccl_ib_disable": "0", "flashinfer_autotune": "0",
        "runtime_scope": "single-host", "runtime_facts": runtime_facts,
        "runtime_facts_sha256": runtime_digest, "cluster_runtime": runtime_digest,
    })
    policy["serving_fingerprint"] = serving_policy_fingerprint(policy)
    return policy


class ImageIdentityTests(unittest.TestCase):
    def test_runtime_fingerprint_matches_across_docker_stores(self: ImageIdentityTests) -> None:
        manifest_digest = "sha256:" + "b" * 64
        layers = ["sha256:" + "c" * 64, "sha256:" + "d" * 64]
        classic_image = {
            "Id": LOCAL_IMAGE_ID, "Os": "linux", "Architecture": "arm64",
            "RootFS": {"Type": "layers", "Layers": layers},
            "Config": {"Env": ["EXAMPLE=1"], "Cmd": ["python3"], "Volumes": None, "AttachStdin": False},
        }
        containerd_image = {
            **classic_image,
            "Id": manifest_digest, "Descriptor": {"Digest": manifest_digest},
            "Config": {"Cmd": ["python3"], "Env": ["EXAMPLE=1"]},
        }
        expected = runtime_fingerprint(classic_image, LOCAL_IMAGE_ID)
        self.assertEqual(runtime_fingerprint(containerd_image, manifest_digest), expected)
        with self.assertRaisesRegex(ValueError, "unexpected image ID"):
            runtime_fingerprint(containerd_image, LOCAL_IMAGE_ID)
        for change in (
            {"RootFS": {"Type": "layers", "Layers": layers[::-1]}},
            {"Config": {"Env": ["EXAMPLE=2"], "Cmd": ["python3"]}},
            {"Architecture": "amd64"},
        ):
            with self.subTest(change=change):
                self.assertNotEqual(runtime_fingerprint({**containerd_image, **change}, manifest_digest), expected)

    def test_policy_loads_immutable_images_and_rejects_mutable_or_malformed_images(
        self: ImageIdentityTests,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            policy_path = Path(temporary) / "serving.json"
            configuration = ExperimentConfig(
                require_provenance=True, out_dir=temporary, config_label="single",
                model="example/model", model_revision=MODEL_REVISION,
                tokenizer="example/model", tokenizer_revision=MODEL_REVISION,
            )
            for image in (LOCAL_IMAGE_ID, REPOSITORY_IMAGE_DIGEST, *INVALID_IMAGES):
                with self.subTest(image=image):
                    policy = create_serving_policy(image)
                    configuration.serving_fingerprint = serving_policy_fingerprint(policy)
                    policy_path.write_text(json.dumps(policy), encoding="utf-8")
                    if image in INVALID_IMAGES:
                        with self.assertRaisesRegex(RuntimeError, "image must be"):
                            load_serving_policy(str(policy_path), configuration)
                    else:
                        loaded_policy, metadata = load_serving_policy(str(policy_path), configuration)
                        self.assertEqual(loaded_policy, policy)
                        self.assertIsNotNone(metadata)

    def test_changed_image_id_invalidates_the_serving_fingerprint(self: ImageIdentityTests) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            policy = create_serving_policy(LOCAL_IMAGE_ID)
            original_fingerprint = serving_policy_fingerprint(policy)
            policy["image"] = "sha256:" + "d" * 64
            self.assertNotEqual(serving_policy_fingerprint(policy), original_fingerprint)
            policy_path = Path(temporary) / "serving.json"
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
            configuration = ExperimentConfig(require_provenance=True, out_dir=temporary)
            with self.assertRaisesRegex(RuntimeError, "reproduce serving_fingerprint"):
                load_serving_policy(str(policy_path), configuration)

    def test_runner_checks_image_identity_before_configuration_or_docker(
        self: ImageIdentityTests,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            docker_log = directory / "docker.log"
            docker = directory / "docker"
            docker.write_text('#!/bin/sh\nprintf called >> "$DOCKER_LOG"\nexit 99\n', encoding="utf-8")
            docker.chmod(0o755)
            missing_configuration = directory / "missing-experiment.yaml"
            environment = dict(os.environ)
            environment.update({
                "ENV_FILE": "/dev/null", "DGX_SPARK_ENV_LOADED": "",
                "SINGLE_NODE_ONLY": "1", "PYTHON": sys.executable,
                "OUT_DIR": str(directory / "campaign"),
                "CONFIG_YAML": str(missing_configuration), "CONCURRENCIES": "1",
                "EXPECTED_CONCURRENCIES": "1", "REPEATS": "1",
                "PATH": str(directory) + os.pathsep + os.environ["PATH"],
                "DOCKER_LOG": str(docker_log),
            })
            for image in (LOCAL_IMAGE_ID, REPOSITORY_IMAGE_DIGEST, *INVALID_IMAGES):
                with self.subTest(image=image):
                    result = subprocess.run(
                        ["bash", str(ROOT / "scripts" / "run_models.sh"), "single"],
                        cwd=ROOT, env={**environment, "VLLM_IMAGE": image},
                        capture_output=True, text=True, check=False, timeout=COMMAND_TIMEOUT_SECONDS,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    if image in INVALID_IMAGES:
                        self.assertIn("repository digest or full local sha256 image ID", result.stderr)
                    else:
                        self.assertIn("FileNotFoundError", result.stderr)
                        self.assertIn(str(missing_configuration), result.stderr)
                    self.assertFalse(docker_log.exists())


class OfflineImageIdentityTests(unittest.TestCase):
    def install_bundle(
        self: OfflineImageIdentityTests, image_id: str, config_digest: str = "", manifest_digest: str = "",
        *, include_models: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="offline image tests ") as temporary:
            directory = Path(temporary)
            bundle = directory / "bundle"
            source = directory / "source"
            commands = directory / "commands"
            installation = directory / "installed"
            for path in (bundle / "wheels", source / "scripts", commands, installation / ".venv" / "bin"):
                path.mkdir(parents=True)
            venv.EnvBuilder(with_pip=False, symlinks=True).create(installation / ".venv")
            requirements = source / "requirements.lock"
            requirements.write_text("# Synthetic offline client fixture.\n", encoding="utf-8")
            (source / "scripts" / "check_environment.py").write_text(
                'import os\nimport sys\n'
                'assert os.environ["VIRTUAL_ENV"] == sys.prefix\n'
                'assert os.environ["PYTHON"] == sys.executable\n'
                'assert os.environ["PYTHONNOUSERSITE"] == "1"\n'
                'print("synthetic client environment validation")\n', encoding="utf-8"
            )
            for name in ("load_env.sh", "activate.sh", "connectx_env.sh", "runtime_defaults.sh"):
                shutil.copy2(ROOT / "scripts" / name, source / "scripts" / name)
            local_configuration = installation / ".env"
            local_configuration.write_text("NODE_SETTING=preserved\n", encoding="utf-8")
            with tarfile.open(bundle / "dgx-spark-benchmark-src.tar.gz", "w:gz") as archive:
                archive.add(source, arcname=".")
            (bundle / "vllm-ray-image.tar.gz").write_bytes(gzip.compress(b"synthetic Docker archive\n"))
            if include_models:
                cached_models = directory / "cached-models/hub"
                cached_models.mkdir(parents=True)
                (cached_models / "synthetic-fixture").write_text("synthetic cache fixture\n", encoding="utf-8")
                with tarfile.open(bundle / "model-cache.tar", "w") as archive:
                    archive.add(cached_models, arcname="hub")
            shutil.copy2(ROOT / "offline" / "install_offline.sh", bundle)
            host_architecture = platform.machine()
            if host_architecture in {"aarch64", "arm64"}:
                target_architecture, image_architecture = "aarch64", "arm64"
            elif host_architecture in {"x86_64", "amd64"}:
                target_architecture, image_architecture = "x86_64", "amd64"
            else:
                self.skipTest(f"unsupported offline target architecture: {host_architecture}")
            (bundle / "BUNDLE_INFO").write_text(
                "bundle_format=2\nderived_image=offline:v1\n"
                f"target_platform=linux/{image_architecture}\ntarget_arch={target_architecture}\n"
                f"target_python={sys.version_info.major}.{sys.version_info.minor}\n"
                "requirements_file=requirements.lock\n"
                f"requirements_sha256={hashlib.sha256(requirements.read_bytes()).hexdigest()}\n"
                "image_archive=vllm-ray-image.tar.gz\nsource_archive=dgx-spark-benchmark-src.tar.gz\n"
                f"model_cache_archive={'model-cache.tar' if include_models else 'none'}\nray_version=2.56.1\n"
                + (f"derived_config_digest={config_digest}\n" if config_digest else "")
                + (f"derived_manifest_digest={manifest_digest}\n" if manifest_digest else ""),
                encoding="utf-8",
            )
            checksums = "".join(
                f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
                for path in sorted(bundle.iterdir()) if path.is_file()
            )
            (bundle / "SHA256SUMS").write_text(checksums, encoding="utf-8")
            docker = commands / "docker"
            docker.write_text(
                '#!/bin/sh\ncase "$*" in\n'
                '  load) cat >/dev/null ;;\n'
                '  "image inspect --format {{.Architecture}} offline:v1") printf "%s\\n" "$TEST_IMAGE_ARCH" ;;\n'
                '  "image inspect --format {{.Id}} offline:v1") printf "%s\\n" "$TEST_IMAGE_ID" ;;\n'
                '  *) exit 99 ;;\nesac\n', encoding="utf-8",
            )
            python = commands / "python3"
            python.write_text(
                '#!/bin/sh\nif [ "$1" = -m ] && [ "$2" = venv ]; then exit 0; fi\n'
                'exec "$REAL_PYTHON" "$@"\n', encoding="utf-8",
            )
            pip = installation / ".venv" / "bin" / "pip"
            pip.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for executable in (docker, python, pip):
                executable.chmod(0o755)
            environment = {
                **os.environ, "PATH": str(commands) + os.pathsep + os.defpath,
                "SRC_DIR": str(installation), "REAL_PYTHON": sys.executable,
                "TEST_IMAGE_ARCH": image_architecture, "TEST_IMAGE_ID": image_id,
                "HOME": str(directory), "ENV_FILE": str(local_configuration),
                "DGX_SPARK_ENV_LOADED": "",
            }
            for name in ("VLLM_IMAGE", "RAY_VERSION", "HF_CACHE"):
                environment.pop(name, None)
            if include_models:
                environment["HF_CACHE"] = "installed model cache"
            result = subprocess.run(
                ["bash", str(bundle / "install_offline.sh")], env=environment,
                capture_output=True, text=True, check=False, timeout=COMMAND_TIMEOUT_SECONDS,
            )
            if result.returncode == 0:
                self.assertEqual(local_configuration.read_text(encoding="utf-8"), "NODE_SETTING=preserved\n")
                loaded_environment = subprocess.run(
                    ["bash", "-c", 'set -eu; source "$1/scripts/activate.sh"; '
                     'printf "%s\\n" "$VLLM_IMAGE" "$RAY_VERSION" "$NODE_SETTING" '
                     '"$PYTHON" "$VIRTUAL_ENV" "$PYTHONNOUSERSITE" "$HF_CACHE"',
                     "offline-runtime-test", str(installation)],
                    env={"PATH": os.defpath, "HOME": str(directory)}, capture_output=True, text=True,
                    check=False, timeout=COMMAND_TIMEOUT_SECONDS,
                )
                self.assertEqual(loaded_environment.returncode, 0, loaded_environment.stderr)
                expected_cache = (bundle / "installed model cache" if include_models else
                                  directory / f".cache/huggingface-{os.getuid()}")
                self.assertEqual(loaded_environment.stdout.splitlines(), [
                    image_id, "2.56.1", "preserved", str(installation / ".venv/bin/python"),
                    str(installation / ".venv"), "1", str(expected_cache),
                ])
                if include_models:
                    self.assertEqual((expected_cache / "hub/synthetic-fixture").read_text(),
                                     "synthetic cache fixture\n")
            else:
                self.assertFalse((installation / ".offline-runtime.env").exists())
            return result

    def test_installer_automatically_loads_local_image_id_without_repository_digest(
        self: OfflineImageIdentityTests,
    ) -> None:
        result = self.install_bundle(LOCAL_IMAGE_ID)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"image loaded: offline:v1 ({LOCAL_IMAGE_ID})", result.stdout)
        self.assertIn("load this machine's verified image ID and Ray version automatically", result.stdout)
        self.assertNotIn("Export on both nodes", result.stdout)
        self.assertNotIn("source scripts/connectx_env.sh", result.stdout)
        self.assertIn("client virtual environment and benchmark settings activated for installation", result.stdout)
        self.assertIn('/scripts/activate.sh"', result.stdout)

    def test_installer_rejects_malformed_local_image_id(self: OfflineImageIdentityTests) -> None:
        result = self.install_bundle("sha256:abc")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid local image ID", result.stderr)
        self.assertNotIn("[offline] extracting source", result.stdout)

    def test_installer_reloads_the_extracted_cache_path_in_a_new_terminal(self) -> None:
        result = self.install_bundle(LOCAL_IMAGE_ID, include_models=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_installer_accepts_either_verified_digest(self: OfflineImageIdentityTests) -> None:
        manifest_digest = "sha256:" + "b" * 64
        for image_id in (LOCAL_IMAGE_ID, manifest_digest):
            with self.subTest(image_id=image_id):
                result = self.install_bundle(image_id, LOCAL_IMAGE_ID, manifest_digest)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"image loaded: offline:v1 ({image_id})", result.stdout)

    def test_installer_rejects_a_local_image_outside_the_bundle(self: OfflineImageIdentityTests) -> None:
        manifest_digest = "sha256:" + "b" * 64
        result = self.install_bundle("sha256:" + "c" * 64, LOCAL_IMAGE_ID, manifest_digest)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"expected bundle image ID {LOCAL_IMAGE_ID} or {manifest_digest}", result.stderr)
        self.assertNotIn("[offline] extracting source", result.stdout)

    def test_installed_defaults_preserve_user_override_precedence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="offline runtime environment ") as temporary:
            root = Path(temporary)
            scripts = root / "scripts"
            scripts.mkdir()
            shutil.copy2(ROOT / "scripts" / "load_env.sh", scripts)
            (root / ".offline-runtime.env").write_text(
                f"export VLLM_IMAGE={LOCAL_IMAGE_ID}\nexport RAY_VERSION=2.56.1\n", encoding="utf-8",
            )
            (root / ".env").write_text("VLLM_IMAGE=dotenv-image\n", encoding="utf-8")
            selected_configuration = root / "selected.env"
            selected_configuration.write_text("RAY_VERSION=2.56.2\n", encoding="utf-8")
            cases = (
                ({}, "dotenv-image", "2.56.1"),
                ({"VLLM_IMAGE": "exported-image"}, "exported-image", "2.56.1"),
                ({"ENV_FILE": str(root / "missing.env")}, LOCAL_IMAGE_ID, "2.56.1"),
                ({"ENV_FILE": str(selected_configuration)}, LOCAL_IMAGE_ID, "2.56.2"),
            )
            for overrides, expected_image, expected_ray in cases:
                with self.subTest(overrides=overrides):
                    result = subprocess.run(
                        ["bash", "-c", 'set -eu; source "$1/scripts/load_env.sh"; '
                         'printf "%s\\n" "$VLLM_IMAGE" "$RAY_VERSION"',
                         "offline-runtime-test", str(root)],
                        env={"PATH": os.defpath, **overrides}, capture_output=True, text=True,
                        check=False, timeout=COMMAND_TIMEOUT_SECONDS,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [expected_image, expected_ray])


if __name__ == "__main__":
    unittest.main()
