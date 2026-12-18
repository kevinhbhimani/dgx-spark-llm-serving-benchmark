"""Regression coverage for launch-level replication and pre-launch validation."""
from __future__ import annotations

import csv
import hashlib
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from scripts import memory_preflight
from scripts import validate_campaign as validator
from scripts import validate_microbench as microbench

ROOT = Path(__file__).resolve().parents[1]


class PlanningReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.models = self.root / "models.yaml"
        self.experiment = self.root / "experiment.yaml"
        self.model = {
            "name": "org/model", "label": "model", "revision": "a" * 40,
            "configs": ["single", "tp2", "pp2"], "max_model_len": 64,
        }
        self.configuration = {
            "buckets": [{"input_len": 16, "output_len": 16}], "measure_s": 10,
        }

    def plan(self):
        self.models.write_text(yaml.safe_dump({"models": [self.model]}))
        self.experiment.write_text(yaml.safe_dump(self.configuration))
        return validator.plan_campaign(self.models, self.experiment, [1, 2], 3)

    def test_plan_exercises_full_measurement_configuration(self):
        cases = (
            {"measure_s": -1}, {"measure_s": float("nan")},
            {"measure_seconds": 10}, {"mode": "invalid"},
            {"min_window_requests": 20, "max_measure_s": 5},
            {"require_power_data": True, "power_backend": "none"},
            {"require_vllm_metrics_data": True, "scrape_vllm_metrics": False},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                original = self.configuration.copy()
                self.configuration.update(overrides)
                with self.assertRaises(validator.CampaignValidationError):
                    self.plan()
                self.configuration = original

    def test_gpu_util_override_changes_expected_and_launch_value(self) -> None:
        with mock.patch.dict(os.environ, {"GPU_UTIL": "0.85"}):
            plan = self.plan()
            self.assertEqual(plan["gpu_utilization"], 0.85)
            self.assertEqual(plan["matrix"][0]["gpu_utilization"], 0.85)
            self.assertEqual(
                validator.validate_models_yaml(self.models)[0].gpu_utilization,
                0.85,
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/models_for_config.py",
                    str(self.models),
                    "single",
                ],
                cwd=ROOT, text=True, capture_output=True, check=True,
            )
        self.assertEqual(result.stdout.strip().split("|")[4], "0.85")

    def test_gpu_util_override_rejects_out_of_range_and_non_finite_values(self) -> None:
        self.models.write_text(yaml.safe_dump({"models": [self.model]}))
        for value in ("0", "1.1", "nan", "inf", "invalid"):
            with self.subTest(value=value), mock.patch.dict(
                os.environ, {"GPU_UTIL": value}
            ):
                with self.assertRaisesRegex(
                    validator.CampaignValidationError, "GPU_UTIL"
                ):
                    validator.validate_models_yaml(self.models)
                result = subprocess.run(
                    [
                        sys.executable,
                        "scripts/models_for_config.py",
                        str(self.models),
                        "single",
                    ],
                    cwd=ROOT, text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("GPU_UTIL", result.stderr)

    def test_trace_context_limit_uses_requests_instead_of_bucket_maximum(self):
        self.configuration["trace_path"] = "trace.jsonl"
        trace = self.root / "trace.jsonl"
        trace.write_text('{"input_len":64,"output_len":1}\n')
        with self.assertRaisesRegex(validator.CampaignValidationError, "needs 65 tokens"):
            self.plan()
        # The trace overrides the buckets, so a smaller trace is also valid
        # when an unused bucket exceeds the configured context limit.
        self.configuration["buckets"][0]["input_len"] = 128
        trace.write_text('{"input_len":8,"max_tokens":8}\n')
        self.assertEqual(self.plan()["largest_request_tokens"], 16)

    def test_plan_rejects_malformed_or_empty_trace_before_a_launch(self):
        self.configuration["trace_path"] = "trace.jsonl"
        trace = self.root / "trace.jsonl"
        for content in ("", "\n", "not json\n", "[]\n", '{"input_len":1.5,"output_len":1}\n'):
            with self.subTest(content=content):
                trace.write_text(content)
                with self.assertRaises(validator.CampaignValidationError):
                    self.plan()

    def test_scheduler_limit_is_positive_fixed_model_policy(self):
        self.model["max_num_seqs"] = 4
        self.plan()
        specs = validator.validate_models_yaml(self.models)
        self.assertEqual(specs[0].max_num_seqs, 4)
        for config in self.model["configs"]:
            result = subprocess.run(
                [sys.executable, "scripts/models_for_config.py", str(self.models), config],
                cwd=ROOT, text=True, capture_output=True, check=True,
            )
            self.assertEqual(result.stdout.strip().split("|")[-1], "4")
        for value in (0, -1, True, None, "4", 4.5, {}):
            with self.subTest(value=value):
                self.model["max_num_seqs"] = value
                with self.assertRaisesRegex(validator.CampaignValidationError, "max_num_seqs"):
                    self.plan()

    def test_archive_only_models_are_excluded_from_campaign_grid(self) -> None:
        archived = {**self.model, "label": "archive-only", "configs": [], "max_model_len": 1}
        self.models.write_text(yaml.safe_dump({"models": [self.model, archived]}))
        self.experiment.write_text(yaml.safe_dump(self.configuration))
        plan = validator.plan_campaign(self.models, self.experiment, [1, 2], 3)
        self.assertEqual(plan["selection"]["excluded_labels"], ["archive-only"])
        self.assertEqual(plan["model_count"], 1)
        with self.assertRaisesRegex(validator.CampaignValidationError, "selection is empty"):
            validator.plan_campaign(self.models, self.experiment, [1], 1, labels=["archive-only"])


class MicrobenchArtifactTests(unittest.TestCase):
    @staticmethod
    def write_interconnect(path, *, transport="roce", mutate=None):
        rows = []
        for collective in ("allreduce", "sendrecv"):
            for size in validator.ALLREDUCE_SIZES:
                rows.append({
                    "collective": collective, "transport": transport,
                    "bytes": size, "avg_s": 0.0001, "min_s": 0.00009,
                    "algbw_GBps": 0, "busbw_GBps": 0,
                })
        if mutate:
            mutate(rows)
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=microbench.INTERCONNECT_FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    def test_valid_complete_artifact_accepts_rounded_zero_bandwidth(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "interconnect.csv"
            for mode, transport in (("roce", "roce"), ("tcp", "tcp-tuned-x4")):
                self.write_interconnect(path, transport=transport)
                microbench.validate_interconnect_csv(path, mode)

    def test_incomplete_mixed_and_nonfinite_artifacts_are_rejected(self):
        mutations = (
            lambda rows: rows.pop(),
            lambda rows: rows[0].update(transport="tcp"),
            lambda rows: rows[0].update(transport="roce?"),
            lambda rows: rows[0].update(avg_s=float("inf")),
            lambda rows: rows[0].update(min_s=1),
            lambda rows: rows[0].update(busbw_GBps=-1),
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "interconnect.csv"
            for mutate in mutations:
                with self.subTest(mutate=mutate):
                    self.write_interconnect(path, mutate=mutate)
                    with self.assertRaises(validator.CampaignValidationError):
                        microbench.validate_interconnect_csv(path)
            self.write_interconnect(path, transport="tcp")
            with self.assertRaisesRegex(validator.CampaignValidationError, "differs from expected"):
                microbench.validate_interconnect_csv(path, "roce")

    def _exercise_gate(self, kind, *, matching=True, transport="roce"):
        function = "allreduce_preflight" if kind == "allreduce" else "sendrecv_once"
        source = (ROOT / "scripts/run_job.sh").read_text()
        body = source.split(f"{function}() {{", 1)[1].split("\n}\n", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            scripts = work / "scripts"
            scripts.mkdir()
            for script in ("validate_campaign.py", "validate_microbench.py"):
                (scripts / script).symlink_to(ROOT / "scripts" / script)
            name = "ray_allreduce_bench.sh" if kind == "allreduce" else "interconnect_extra_bench.sh"
            wrapper = scripts / name
            wrapper.write_text('#!/bin/bash\nif [[ "${1:-}" == "--fingerprint-only" ]]; then echo identity; else echo RERUN; fi\n')
            wrapper.chmod(0o755)
            campaign = work / "campaign"
            out = campaign / "results"
            out.mkdir(parents=True)
            artifact_id = "identity" if matching else "old-identity"
            if kind == "allreduce":
                artifact = out / f"allreduce_ray_{artifact_id}_fixture.csv"
                artifact.write_text(
                    ",".join(validator.ALLREDUCE_FIELDS) + "\n" + "".join(
                        f"{size},0.0001,0.00009,0.000,0.000\n"
                        for size in validator.ALLREDUCE_SIZES
                    )
                )
            else:
                self.write_interconnect(out / f"interconnect_extra_{artifact_id}_fixture.csv", transport=transport)
            environment = os.environ.copy()
            environment.update(
                OUT_DIR=str(campaign), CAMPAIGN_RESULTS_DIR=str(out),
                PYTHON=sys.executable, NCCL_IB_DISABLE="0",
            )
            result = subprocess.run(
                ["bash", "-c", f"log() {{ :; }}\n{function}() {{{body}\n}}\n{function}"],
                cwd=work, env=environment, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

    def test_allreduce_preflight_always_runs_with_matching_saved_artifact(self):
        self.assertIn("RERUN", self._exercise_gate("allreduce"))

    def test_interconnect_reuse_preserves_valid_small_transfer_rounding(self):
        self.assertNotIn("RERUN", self._exercise_gate("interconnect"))

    def test_stale_or_wrong_transport_interconnect_artifact_is_not_reused(self):
        self.assertIn("RERUN", self._exercise_gate("interconnect", matching=False))
        self.assertIn("RERUN", self._exercise_gate("interconnect", transport="tcp"))


class LaunchMemoryTests(unittest.TestCase):
    def _check_memory(self, scope: str, readings: list[tuple[int, int]],
                      nodes: tuple[str, ...] = ("head", "worker")) -> tuple[bool, str]:
        gibibyte_in_kibibytes = 1 << 20
        meminfo = mock.Mock(side_effect=[
            StringIO(f"MemTotal: {100 * gibibyte_in_kibibytes} kB\n"
                     f"MemFree: {free * gibibyte_in_kibibytes} kB\n"
                     f"MemAvailable: {available * gibibyte_in_kibibytes} kB\n")
            for free, available in readings
        ])
        ray = mock.Mock()
        ray.nodes.return_value = [
            {"NodeManagerAddress": ip, "Alive": True, "Resources": {"GPU": 1}}
            for ip in nodes
        ]
        ray.remote.side_effect = lambda **_: lambda function: mock.Mock(remote=function)
        ray.get.side_effect = lambda result, **_: result
        output = StringIO()
        with (
            mock.patch.dict(sys.modules, {"ray": ray}),
            mock.patch.dict(os.environ, {"GPU_UTIL": "0.8", "EXPECTED_RAY_IPS": " ".join(nodes),
                                         "HF_HUB_CACHE": "/fixture/cache", "RAY_memory_usage_threshold": "0.95"}),
            mock.patch.object(sys, "argv", ["memory_preflight.py", scope]),
            mock.patch.object(memory_preflight, "container_memory", return_value=None),
            mock.patch("builtins.open", meminfo),
            mock.patch("os.walk", return_value=[]),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            result = memory_preflight.main()
        return result == 0, output.getvalue()

    def test_available_memory_allows_low_free_memory_after_reclaim_attempt(self) -> None:
        for scope, readings in (
            ("local", [(63, 79), (63, 80)]),
            ("cluster", [(63, 85), (90, 90), (63, 85), (90, 90)]),
        ):
            with self.subTest(scope=scope):
                passed, output = self._check_memory(scope, readings)
                self.assertTrue(passed, output)
                self.assertIn("attempting clean HF file-page reclamation", output)
                self.assertIn("(free 63.0 GiB), need 80.0 GiB", output)

    def test_available_memory_below_target_rejects_local_or_worker_launch(self) -> None:
        for scope, readings, node in (
            ("local", [(77, 77)], "local"),
            ("cluster", [(90, 90), (81, 81)], "worker"),
        ):
            with self.subTest(scope=scope):
                passed, output = self._check_memory(scope, readings)
                self.assertFalse(passed, output)
                self.assertRegex(output, f"MEMORY PREFLIGHT FAILED:.*{node}")

    def test_ray_reserve_and_final_recheck_cover_three_and_four_nodes(self) -> None:
        for count in (3, 4):
            with self.subTest(count=count):
                nodes = tuple(f"node-{index}" for index in range(count))
                readings = [(90, 90)] * (count - 1) + [(70, 84)]
                readings += [(80, 84)] + [(90, 90)] * (count - 1)
                passed, output = self._check_memory("cluster", readings, nodes)
                self.assertFalse(passed, output)
                self.assertIn("+ 5.0 GiB Ray reserve", output)
                self.assertRegex(output, "MEMORY PREFLIGHT FAILED:.*node-0")
                self.assertTrue(all(f"node {node}: available" in output for node in nodes))

    def test_wrong_gpu_membership_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "membership changed"):
            memory_preflight.verify_membership([
                {"NodeManagerAddress": "head", "Alive": True, "Resources": {"GPU": 2}},
            ], {"head"})

    def test_cgroup_limit_caps_ray_admission(self) -> None:
        gibibyte = memory_preflight.GIBIBYTE
        with (
            mock.patch.object(memory_preflight, "meminfo", return_value=(90 * gibibyte, 95 * gibibyte, 100 * gibibyte)),
            mock.patch.object(memory_preflight, "container_memory", return_value=(85 * gibibyte, 80 * gibibyte)),
            mock.patch.dict(os.environ, {"RAY_memory_usage_threshold": "0.95"}),
        ):
            reading = memory_preflight.memory_budget(0.8, True)
        self.assertEqual(reading.usable, 80 * gibibyte)
        self.assertFalse(memory_preflight.report("fixture", reading))


class ReplicateLaunchTests(unittest.TestCase):
    def _launch_ids(self, **overrides):
        source = (ROOT / "scripts/run_models.sh").read_text()
        body = "FAILURES=0" + source.split("\nFAILURES=0", 1)[1]
        environment = os.environ.copy()
        # STATUS_MISSING is initialized above the extracted loop.
        environment.update(
            REPEATS="3", ONLY_REPEAT="", STATUS_ONLY="0", CANARY_ONLY="0",
            STATUS_MISSING="0", CONFIG="single", OUT_DIR="results",
            CAMPAIGN_RESULTS_DIR="results/results",
            LAST_SERVER_LOG="", MODEL_MEMORY_FAILURE_STATUS="4",
        )
        environment.update(overrides)
        result = subprocess.run(
            ["bash", "-c", 'set -euo pipefail\nENTRIES=("m|org/model|revision|64|0.8|||||4")\n'
             'run_one() { printf "LAUNCH=%s LIMIT=%s\\n" "$ONLY_REPEAT" "${10}"; }\n' + body],
            cwd=ROOT, env=environment, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line for line in result.stdout.splitlines() if line.startswith("LAUNCH=")]

    def test_direct_wrapper_starts_one_launch_per_replicate(self):
        self.assertEqual(self._launch_ids(), [f"LAUNCH={i} LIMIT=4" for i in (1, 2, 3)])
        self.assertEqual(self._launch_ids(ONLY_REPEAT="2"), ["LAUNCH=2 LIMIT=4"])

    def test_status_and_canary_are_not_repeated(self):
        self.assertEqual(self._launch_ids(STATUS_ONLY="1"), ["LAUNCH= LIMIT=4"])
        self.assertEqual(self._launch_ids(CANARY_ONLY="1"), ["LAUNCH= LIMIT=4"])

    def test_memory_failure_skips_replicates_and_advances_to_next_model(self) -> None:
        source = (ROOT / "scripts/run_models.sh").read_text()
        body = "FAILURES=0" + source.split("\nFAILURES=0", 1)[1]
        setup = r'''
set -euo pipefail
ENTRIES=('large|org/large|revision|64|0.9' 'small|org/small|revision|64|0.8')
MODEL_MEMORY_FAILURE_STATUS=4
CONFIG=single SINGLE_CONTAINER=standalone STATUS_ONLY=0 CANARY_ONLY=0
ONLY_REPEAT='' REPEATS=2 LAST_SERVER_LOG='' RUNTIME_SCOPE=local LOCAL_IP=127.0.0.1
OUT_DIR=campaign CAMPAIGN_LOGS_DIR=campaign/logs CAMPAIGN_RESULTS_DIR=campaign/results
wait_for_resources_idle() { return 0; }
run_one() {
  echo "$1:$ONLY_REPEAT"
  LAST_FAILURE_STAGE=readiness-canary
  if [[ "$1" == large ]]; then return "$MODEL_MEMORY_FAILURE_STATUS"; fi
}
'''
        result = subprocess.run(
            ["bash", "-c", setup + body],
            cwd=ROOT, text=True, capture_output=True, check=False, timeout=15,
        )
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["large:1", "small:1", "small:2"])


class StartupStallWatchdogTests(unittest.TestCase):
    HEARTBEAT = (
        "(EngineCore pid=1) INFO [shm_broadcast.py:801] No available shared "
        "memory broadcast block found in 60 seconds."
    )

    def _wait_ready(self, appended_line, **overrides):
        """Run run_models.sh's wait_ready with a server that never becomes
        ready and appends one line to its log per poll."""
        source = (ROOT / "scripts/run_models.sh").read_text()
        start = source.index("STARTUP_HEARTBEAT_PATTERN=")
        end = source.index("\n}\n", source.index("wait_ready() {", start)) + 3
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "server.log"
            log.write_text("[launch] pp2\nAutotuning process ends\n")
            environment = os.environ.copy()
            environment.update(
                READY_TIMEOUT="60", READY_STALL_TIMEOUT="20", LAUNCH_PID="",
                LOG=str(log), LINE=appended_line, FORMAT="%s\\n",
            )
            environment.update(overrides)
            script = (
                "set -uo pipefail\n"
                "sleep() { :; }\n"
                'polls=0\n'
                'server_ready() { polls=$((polls + 1)); '
                'printf "$FORMAT" "${LINE//@@/$polls}" >> "$LOG"; return 1; }\n'
                "server_contract() { return 0; }\n"
                + source[start:end]
                + 'wait_ready model "$LOG"\n'
            )
            return subprocess.run(
                ["bash", "-c", script], cwd=ROOT, env=environment,
                text=True, capture_output=True, check=False,
            )

    def test_engine_heartbeats_alone_are_reported_as_a_hang(self):
        result = self._wait_ready(self.HEARTBEAT)
        self.assertEqual(result.returncode, 1)
        self.assertIn("treating the launch as hung", result.stderr)
        self.assertIn("Autotuning process ends", result.stderr)
        self.assertNotIn("timed out after", result.stderr)

    def test_new_worker_output_keeps_waiting_until_ready_timeout(self):
        result = self._wait_ready("loading shard @@")
        self.assertEqual(result.returncode, 1)
        self.assertIn("timed out after 60s", result.stderr)
        self.assertNotIn("treating the launch as hung", result.stderr)

    def test_progress_bar_redraws_count_as_progress(self):
        # tqdm redraws one line with "\r", so the line count never changes.
        result = self._wait_ready("Loading shards: @@/17", FORMAT="\\r%s")
        self.assertIn("timed out after 60s", result.stderr)
        self.assertNotIn("treating the launch as hung", result.stderr)

    def test_zero_disables_the_stall_watchdog(self):
        result = self._wait_ready(self.HEARTBEAT, READY_STALL_TIMEOUT="0")
        self.assertIn("timed out after 60s", result.stderr)
        self.assertNotIn("treating the launch as hung", result.stderr)


if __name__ == "__main__":
    unittest.main()
