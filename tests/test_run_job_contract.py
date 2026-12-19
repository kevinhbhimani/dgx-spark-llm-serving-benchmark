from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from utils.campaign_output import fingerprint_identity, prepare_campaign


ROOT = Path(__file__).resolve().parents[1]


def write_test_topology(directory: Path) -> Path:
    hostname = socket.gethostname().split(".", maxsplit=1)[0]
    topology = directory / "cluster.yaml"
    topology.write_text(f"""schema_version: 1
head_node: spark_a
rendezvous_rail: rail_0
ray_port: 6379
nodes:
  - id: spark_a
    hostname: {hostname}
    ssh_target: {hostname}
    interfaces:
      - rail: rail_0
        name: cx0
        ipv4: 192.0.2.10/24
  - id: spark_b
    hostname: spark-b
    ssh_target: spark-b
    interfaces:
      - rail: rail_0
        name: cx0
        ipv4: 192.0.2.11/24
""")
    return topology


class RunJobContractTests(unittest.TestCase):
    def test_explicit_out_dir_rejects_incompatible_campaign_in_plan_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            output = directory / "campaign"
            prepare_campaign(output, fingerprint_identity([], ["run=previous"]))
            marker = output / "results" / "campaign_run.json"
            marker_before = marker.read_bytes()
            environment = os.environ.copy()
            environment.pop("SINGLE_NODE_ONLY", None)
            environment.pop("DGX_SPARK_ENV_LOADED", None)
            environment.update({
                "PYTHON": sys.executable,
                "TOPOLOGY_PYTHON": sys.executable,
                "PLAN_ONLY": "1",
                "OUT_DIR": str(output),
                "CLUSTER_CONFIG": str(write_test_topology(directory)),
            })
            result = subprocess.run(
                ["bash", "scripts/run_job.sh"],
                cwd=ROOT,
                env=environment,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not a compatible resume", result.stderr)
            self.assertEqual(marker.read_bytes(), marker_before)
            self.assertFalse((output / "logs").exists())

    def test_plan_honors_model_and_experiment_yaml_and_clears_other_inherited_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            topology = write_test_topology(Path(temporary))
            model_yaml = Path(temporary) / "alternate-models.yaml"
            model_yaml.write_bytes((ROOT / "configs/default/models.yaml").read_bytes())
            experiment_yaml = Path(temporary) / "alternate-experiment.yaml"
            experiment_yaml.write_bytes((ROOT / "configs/default/experiment.yaml").read_bytes())
            environment = os.environ.copy()
            environment.pop("SINGLE_NODE_ONLY", None)
            environment.pop("DGX_SPARK_ENV_LOADED", None)
            environment.update({
                "PYTHON": sys.executable,
                "TOPOLOGY_PYTHON": sys.executable,
                "PLAN_ONLY": "1",
                "OUT_DIR": str(Path(temporary) / "campaign"),
                "CLUSTER_CONFIG": str(topology),
                "CONCURRENCIES": "1 2",
                "EXPECTED_CONCURRENCIES": "2 1",
                "MODELS_YAML": str(model_yaml),
                "CONFIG_YAML": str(experiment_yaml),
                "POWER_BACKEND": "none",
                "CANARY_ONLY": "1",
                "MODEL_LABELS": "one-model-only",
            })
            result = subprocess.run(
                ["bash", "scripts/run_job.sh"],
                cwd=ROOT,
                env=environment,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"MODELS_YAML={model_yaml}", result.stdout)
        self.assertIn(f"CONFIG_YAML={experiment_yaml}", result.stdout)
        self.assertIn("POWER_BACKEND=<CONFIG_YAML>", result.stdout)
        self.assertIn("MODEL_LABELS=<all>", result.stdout)
        self.assertIn("CANARY_ONLY=0", result.stdout)
        self.assertIn("expected concurrency order: 1 2", result.stdout)
        # Replicates are the default design, not an opt-in extra rectangle.
        self.assertIn("REPEATS=3 independent launches", result.stdout)
        self.assertIn("PURGE_WEIGHTS=1", result.stdout)

    def _plan(self, **overrides):
        with tempfile.TemporaryDirectory() as temporary:
            topology = write_test_topology(Path(temporary))
            environment = os.environ.copy()
            environment.pop("SINGLE_NODE_ONLY", None)
            environment.pop("DGX_SPARK_ENV_LOADED", None)
            for name in ("FULL_REPEATS", "REPEAT_CONCS", "REPEAT_TOTAL",
                         "CAMPAIGN_CONFIGS", "CAMPAIGN_LABELS", "REPEATS"):
                environment.pop(name, None)
            environment.update({"PYTHON": sys.executable,
                                "TOPOLOGY_PYTHON": sys.executable,
                                "PLAN_ONLY": "1",
                                "OUT_DIR": str(Path(temporary) / "campaign"),
                                "CLUSTER_CONFIG": str(topology), **overrides})
            return subprocess.run(
                ["bash", "scripts/run_job.sh"], cwd=ROOT, env=environment,
                text=True, capture_output=True, timeout=15, check=False,
            )

    def test_retired_repeat_knobs_fail_closed(self):
        # A stale FULL_REPEATS=1 must not silently be read as "one repeat".
        for name in ("FULL_REPEATS", "REPEAT_CONCS", "REPEAT_TOTAL"):
            with self.subTest(name=name):
                result = self._plan(**{name: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("replaced by REPEATS", result.stderr)

    def test_runner_forces_offline_hub_and_transformers(self: RunJobContractTests) -> None:
        source = (ROOT / "scripts/run_job.sh").read_text()
        start = source.index("source scripts/connectx_env.sh || exit 1")
        end = source.index('if [[ "$SINGLE_NODE_ONLY" == "1" && "${PURGE_WORKER')
        setup = "set -euo pipefail\n" + source[start:end]
        environment = {**os.environ, "SINGLE_NODE_ONLY": "1", "ENV_FILE": "/dev/null",
                       "HF_HUB_OFFLINE": "0",
                       "TRANSFORMERS_OFFLINE": "0"}
        environment.pop("DGX_SPARK_ENV_LOADED", None)
        result = subprocess.run(
            ["bash", "-c", setup + '\nprintf "%s %s" "$HF_HUB_OFFLINE" "$TRANSFORMERS_OFFLINE"'],
            cwd=ROOT, env=environment, text=True, capture_output=True,
            timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "1 1")

    def test_missing_local_snapshot_stops_before_mirroring(self: RunJobContractTests) -> None:
        source = (ROOT / "scripts/run_job.sh").read_text()
        start = source.index("\nacquire_group() {\n") + 1
        end = source.index("\n}\n", start) + 3
        script = '''set -euo pipefail
env() { echo "$*"; return 1; }
'''
        result = subprocess.run(
            ["bash", "-c", script + source[start:end] + "\nacquire_group model-a 1"],
            text=True, capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("scripts/predownload.sh all", result.stdout)
        self.assertNotIn("mirror_worker_cache", result.stdout)

    def test_offline_campaign_mirrors_and_purges_each_finished_model(self) -> None:
        source = (ROOT / "scripts/run_job.sh").read_text()
        functions: list[str] = []
        for name in (
            "acquire_group", "purge_model_cache_group", "purge_local_model_group",
            "canary_pass", "measure_group",
        ):
            start = source.index(f"\n{name}() {{\n") + 1
            end = source.index("\n}\n", start) + 3
            functions.append(source[start:end])
        with tempfile.TemporaryDirectory() as temporary:
            script = r'''
set -euo pipefail
log() { :; }
ray_ok() { return 0; }
run_child() { "$@"; }
leg() { shift; "$@"; }
group_status() { return 3; }
canary_identity() { echo identity; }
env() { printf '%s\n' "$*"; }
SINGLE_NODE_ONLY=0
PURGE_WEIGHTS=1
HF_ARCHIVE=/archive
REPEATS=2
CONCURRENCIES='1 4'
ALLOW_CANARY_FAILURES=0
MODEL_MEMORY_FAILURE_STATUS=4
declare -A MEMORY_FAILED_PLACEMENTS=()
FAILED=()
MODEL_GROUPS=('model-a|1|1:single:model-a;1:tp2:model-a;2:tp2:model-a;2:single:model-a')
'''
            result = subprocess.run(
                ["bash", "-c", script + "\n".join(functions)
                 + '\ncanary_pass\nmeasure_group model-a 1 "${MODEL_GROUPS[0]##*|}"\n'],
                env={**os.environ, "CAMPAIGN_RESULTS_DIR": temporary},
                text=True, capture_output=True, timeout=15, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            commands = result.stdout.splitlines()
            self.assertEqual(sum("scripts/predownload.sh" in line for line in commands), 2)
            self.assertEqual(sum("scripts/mirror_worker_cache.sh" in line for line in commands), 2)
            self.assertEqual(sum("scripts/run_models.sh" in line for line in commands), 6)
            cleanups = [line for line in commands if "scripts/purge_model_cache.sh" in line]
            self.assertEqual(len(cleanups), 2)
            for cleanup in cleanups:
                self.assertIn("PURGE_COMPILE_CACHE=1", cleanup)
                self.assertIn("PURGE_WEIGHTS=1", cleanup)

    def test_campaign_continues_after_canary_and_measurement_memory_failures(self) -> None:
        source = (ROOT / "scripts/run_job.sh").read_text()
        functions: list[str] = []
        for name in ("leg", "canary_pass", "measure_group"):
            start = source.index(f"\n{name}() {{\n") + 1
            end = source.index("\n}\n", start) + 3
            functions.append(source[start:end])
        setup = r'''
set -euo pipefail
log() { echo "$*" >&2; }
ray_ok() { return 0; }
run_child() { "$@"; }
acquire_group() { return 0; }
purge_compile_cache_group() { return 0; }
purge_local_model_group() { return 0; }
wait_for_resources_idle() { return 0; }
group_status() { return 3; }
env() {
  local configuration="${@: -1}"
  if [[ "$*" == *CANARY_ONLY=1* ]]; then
    echo "canary:$configuration"
    [[ "$configuration" == single ]] && return "$FIRST_CANARY_STATUS"
    return "$OTHER_CANARY_STATUS"
  fi
  configuration="${@: -2:1}"
  echo "measure:$configuration"
  [[ "$configuration" == tp2 ]] && return "$MODEL_MEMORY_FAILURE_STATUS"
  return 0
}
SINGLE_NODE_ONLY=0 WORKER_SCOPE=required PURGE_WEIGHTS=1 REPEATS=2 CONCURRENCIES=1
ALLOW_CANARY_FAILURES=0 MODEL_MEMORY_FAILURE_STATUS=4
FAILED=()
declare -A MEMORY_FAILED_PLACEMENTS=()
MODEL_GROUPS=('model-a|1|1:single:model-a;1:tp2:model-a;1:pp2:model-a;2:tp2:model-a;2:pp2:model-a;2:single:model-a')
'''
        for first_status, other_status, expected_status in ((4, 0, 0), (1, 0, 1), (4, 4, 1)):
            with self.subTest(first_status=first_status, other_status=other_status):
                result = subprocess.run(
                    ["bash", "-c", setup + "\n".join(functions)
                     + '\ncanary_pass\nmeasure_group model-a 1 "${MODEL_GROUPS[0]##*|}"\n'],
                    env={**os.environ, "FIRST_CANARY_STATUS": str(first_status),
                         "OTHER_CANARY_STATUS": str(other_status)},
                    text=True, capture_output=True, timeout=15, check=False,
                )
                self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
                expected_commands = ["canary:single", "canary:tp2", "canary:pp2"]
                if expected_status == 0:
                    expected_commands += ["measure:tp2", "measure:pp2", "measure:pp2"]
                self.assertEqual(
                    [line for line in result.stdout.splitlines()
                     if line.startswith(("canary:", "measure:"))],
                    expected_commands,
                )

    def test_smoke_reuses_validated_cache_for_canary_and_replicates(self) -> None:
        source = (ROOT / "scripts/hardware_smoke.sh").read_text()
        start = source.index('step "validate cached snapshot"')
        end = source.index('step "resume status', start)
        setup = r"""
set -euo pipefail
step() { :; }
function scripts/predownload.sh() { printf 'validate %s\n' "$*"; }
function scripts/run_models.sh() {
    printf 'serve cache=%s canary=%s repeat=%s %s\n' \
        "${RUN_JOB_CACHE_READY:-0}" "${CANARY_ONLY:-0}" "${ONLY_REPEAT:-0}" "$*"
}
"""
        result = subprocess.run(
            ["bash", "-c", setup + source[start:end]],
            text=True, capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "validate single",
            "serve cache=1 canary=1 repeat=0 single",
            "serve cache=1 canary=0 repeat=1 single --skip-done",
            "serve cache=1 canary=0 repeat=2 single --skip-done",
        ])

    def test_campaign_subset_knobs_are_validated(self):
        result = self._plan(CAMPAIGN_CONFIGS="tp2 tp4")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CAMPAIGN_CONFIGS", result.stderr)

        result = self._plan(CAMPAIGN_CONFIGS="tp2 pp2",
                            CAMPAIGN_LABELS="llama3.1-8b")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("selection: labels=llama3.1-8b configs=tp2 pp2",
                      result.stdout)

        result = self._plan(REPEATS="0")
        self.assertNotEqual(result.returncode, 0)

    def test_solo_plan_does_not_read_cluster_yaml(self):
        result = self._plan(
            SINGLE_NODE_ONLY="1",
            CLUSTER_CONFIG="/does/not/exist/cluster.yaml",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("configs=single", result.stdout)
        self.assertIn("SINGLE_NODE_ONLY=1", result.stdout)

    def test_solo_rejects_dual_configs_before_campaign_planning(self):
        result = self._plan(SINGLE_NODE_ONLY="1", CAMPAIGN_CONFIGS="tp2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CAMPAIGN_CONFIGS", result.stderr)

    def test_solo_rejects_worker_purge_before_campaign_planning(self):
        result = self._plan(SINGLE_NODE_ONLY="1", PURGE_WORKER="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PURGE_WORKER=1", result.stderr)

    def _run_with_dead_worker(self, function_name: str, call: str) -> subprocess.CompletedProcess[str]:
        """Run one run_job.sh function while acquire/mirror and purge both
        fail, as they do after the worker node stops."""
        source = (ROOT / "scripts/run_job.sh").read_text()
        start = source.index(f"\n{function_name}() {{\n") + 1
        end = source.index("\n}\n", start) + 3
        purge_start = source.index("\npurge_local_model_group() {\n") + 1
        purge_end = source.index("\n}\n", purge_start) + 3
        script = (
            "set -uo pipefail\n"
            'log() { echo "[job] $*"; }\n'
            "ray_ok() { return 0; }\n"
            'run_child() { "$@"; }\n'
            "acquire_group() { return 1; }\n"
            "purge_compile_cache_group() { return 1; }\n"
            'purge_model_cache_group() { return 7; }\n'
            "HF_ARCHIVE=/archive\n"
            "group_status() { return 3; }\n"
            "PURGE_WEIGHTS=1\n"
            "SINGLE_NODE_ONLY=0\n"
            "FAILED=()\n"
            "MODEL_GROUPS=('model-a|1|1:tp2:model-a')\n"
            + source[purge_start:purge_end] + source[start:end]
            + call + "\n"
        )
        return subprocess.run(
            ["bash", "-c", script], cwd=ROOT, text=True,
            capture_output=True, timeout=15, check=False,
        )

    def test_acquire_failure_is_logged_before_a_purge_abort(self):
        for function_name, call in (
            ("canary_pass", "canary_pass"),
            ("measure_group", "measure_group model-a 1 1:tp2:model-a"),
        ):
            with self.subTest(function=function_name):
                result = self._run_with_dead_worker(function_name, call)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("acquire/mirror FAILED for model-a", result.stdout)
                self.assertIn("local model cache purge FAILED (rc=7)", result.stdout)
                self.assertLess(result.stdout.index("acquire/mirror FAILED"),
                                result.stdout.index("local model cache purge FAILED"))


if __name__ == "__main__":
    unittest.main()
