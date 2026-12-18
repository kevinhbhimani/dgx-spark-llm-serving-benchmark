from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PREFLIGHT_STAGES: tuple[str, ...] = (
    "output-writes",
    "plan",
    "connectx",
    "hardware-smoke",
    "campaign-canary",
)


class SerialCampaignRunnerTests(unittest.TestCase):
    def setUp(self: SerialCampaignRunnerTests) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.fixture_root = self.root / "repo"
        self.scripts_directory = self.fixture_root / "scripts"
        self.utils_directory = self.fixture_root / "utils"
        self.scripts_directory.mkdir(parents=True)
        self.utils_directory.mkdir()

        self.runner_path = self.scripts_directory / "run_preflight_then_benchmark.sh"
        shutil.copy2(ROOT / "scripts/run_preflight_then_benchmark.sh", self.runner_path)
        shutil.copy2(ROOT / "scripts/load_env.sh", self.scripts_directory)
        shutil.copy2(ROOT / "utils/campaign_output.py", self.utils_directory)
        self.runner_path.chmod(0o755)

        self.preflight_stage_log = self.root / "preflight-stages.log"
        self.preflight_out_dir_log = self.root / "preflight-out-dir.log"
        self.benchmark_log = self.root / "benchmark.log"
        self.mode_log = self.root / "mode.log"
        self.preflight_canary_policy_log = self.root / "preflight-canary-policy.log"
        self.campaign_out_dir = self.root / "campaign"

        self._write_executable(
            self.scripts_directory / "preflight.sh",
            """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$OUT_DIR" > "$PREFLIGHT_OUT_DIR_LOG"
printf '%s\\n' "$SINGLE_NODE_ONLY" > "$MODE_LOG"
printf '%s\\n' "$ALLOW_CANARY_FAILURES" > "$PREFLIGHT_CANARY_POLICY_LOG"
for stage in output-writes plan connectx hardware-smoke campaign-canary; do
  printf '%s\\n' "$stage" >> "$PREFLIGHT_STAGE_LOG"
  if [[ "${FAIL_STAGE:-}" == "$stage" ]]; then
    exit "$FAIL_STATUS"
  fi
done
""",
        )
        self._write_executable(
            self.scripts_directory / "run_job.sh",
            """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$OUT_DIR" "$PLAN_ONLY" "$STOP_AFTER_CANARY" \\
  "$ALLOW_CANARY_FAILURES" "$SINGLE_NODE_ONLY" > "$BENCHMARK_LOG"
""",
        )

    def tearDown(self: SerialCampaignRunnerTests) -> None:
        self.temporary_directory.cleanup()

    def _write_executable(
        self: SerialCampaignRunnerTests, path: Path, contents: str
    ) -> None:
        path.write_text(contents, encoding="utf-8")
        path.chmod(0o755)

    def _run_runner(
        self: SerialCampaignRunnerTests,
        *,
        fail_stage: str = "",
        fail_status: int = 1,
        single_node_only: str | None = None,
        campaign_configs: str | None = None,
        purge_worker: str | None = None,
        dotenv_mode: str | None = None,
        allow_canary_failures: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment.pop("SINGLE_NODE_ONLY", None)
        environment.pop("DGX_SPARK_ENV_LOADED", None)
        environment.pop("CAMPAIGN_CONFIGS", None)
        environment.pop("ALLOW_CANARY_FAILURES", None)
        environment["ENV_FILE"] = str(self.fixture_root / ".env")
        if dotenv_mode is not None:
            (self.fixture_root / ".env").write_text(
                f"SINGLE_NODE_ONLY={dotenv_mode}\\n", encoding="utf-8"
            )
        else:
            (self.fixture_root / ".env").unlink(missing_ok=True)
        if single_node_only is not None:
            environment["SINGLE_NODE_ONLY"] = single_node_only
        if campaign_configs is not None:
            environment["CAMPAIGN_CONFIGS"] = campaign_configs
        if purge_worker is not None:
            environment["PURGE_WORKER"] = purge_worker
        if allow_canary_failures is not None:
            environment["ALLOW_CANARY_FAILURES"] = allow_canary_failures
        environment.update(
            {
                "OUT_DIR": str(self.campaign_out_dir),
                "PYTHON": sys.executable,
                "PREFLIGHT_STAGE_LOG": str(self.preflight_stage_log),
                "PREFLIGHT_OUT_DIR_LOG": str(self.preflight_out_dir_log),
                "BENCHMARK_LOG": str(self.benchmark_log),
                "MODE_LOG": str(self.mode_log),
                "PREFLIGHT_CANARY_POLICY_LOG": str(self.preflight_canary_policy_log),
                "FAIL_STAGE": fail_stage,
                "FAIL_STATUS": str(fail_status),
            }
        )
        return subprocess.run(
            [str(self.runner_path)],
            cwd=self.fixture_root,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_preflight_failures_stop_before_the_benchmark(
        self: SerialCampaignRunnerTests,
    ) -> None:
        failure_cases: tuple[tuple[str, int], ...] = (
            ("output-writes", 11),
            ("plan", 12),
            ("connectx", 13),
            ("hardware-smoke", 14),
            ("campaign-canary", 15),
        )
        for fail_stage, expected_status in failure_cases:
            with self.subTest(fail_stage=fail_stage):
                self.preflight_stage_log.unlink(missing_ok=True)
                self.preflight_out_dir_log.unlink(missing_ok=True)
                self.benchmark_log.unlink(missing_ok=True)

                result = self._run_runner(
                    fail_stage=fail_stage,
                    fail_status=expected_status,
                )

                self.assertEqual(result.returncode, expected_status)
                self.assertIn("full benchmark was not started", result.stderr)
                self.assertEqual(
                    self.preflight_stage_log.read_text(encoding="utf-8").splitlines(),
                    list(PREFLIGHT_STAGES[: PREFLIGHT_STAGES.index(fail_stage) + 1]),
                )
                self.assertFalse(self.benchmark_log.exists())

    def test_successful_preflight_starts_full_benchmark_with_campaign_settings(
        self: SerialCampaignRunnerTests,
    ) -> None:
        result = self._run_runner()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.preflight_out_dir_log.read_text(encoding="utf-8").strip(),
            str(self.campaign_out_dir),
        )
        self.assertEqual(
            self.preflight_stage_log.read_text(encoding="utf-8").splitlines(),
            list(PREFLIGHT_STAGES),
        )
        self.assertEqual(
            self.benchmark_log.read_text(encoding="utf-8").splitlines(),
            [str(self.campaign_out_dir), "0", "0", "0", "0"],
        )
        self.assertEqual(self.preflight_canary_policy_log.read_text(encoding="utf-8").strip(), "0")

    def test_canary_failure_opt_in_reaches_both_stages(self: SerialCampaignRunnerTests) -> None:
        result = self._run_runner(allow_canary_failures="1")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.preflight_canary_policy_log.read_text(encoding="utf-8").strip(), "1")
        self.assertEqual(
            self.benchmark_log.read_text(encoding="utf-8").splitlines(),
            [str(self.campaign_out_dir), "0", "0", "1", "0"],
        )

        self.benchmark_log.unlink()
        result = self._run_runner(
            allow_canary_failures="1", fail_stage="connectx", fail_status=13,
        )
        self.assertEqual(result.returncode, 13, result.stdout + result.stderr)
        self.assertFalse(self.benchmark_log.exists())

    def test_invalid_canary_failure_policy_stops_before_preflight(self: SerialCampaignRunnerTests) -> None:
        result = self._run_runner(allow_canary_failures="yes")

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse(self.preflight_stage_log.exists())

    def test_forced_canary_stage_preserves_failure_policy(self: SerialCampaignRunnerTests) -> None:
        source = (ROOT / "scripts/preflight.sh").read_text(encoding="utf-8")
        start = source.index('\nrun_step "Run campaign gates,')
        script = 'run_step() { shift 2; "$@"; }\n' + source[start:]
        self._write_executable(
            self.scripts_directory / "run_job.sh",
            '#!/usr/bin/env bash\nprintf "%s\\n" "$CANARY_FIRST" "$STOP_AFTER_CANARY" "$ALLOW_CANARY_FAILURES"\n',
        )
        for policy in ("0", "1"):
            with self.subTest(policy=policy):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={**os.environ, "HERE": str(self.fixture_root),
                         "CAMPAIGN_PREFLIGHT_OUT_DIR": str(self.campaign_out_dir),
                         "ALLOW_CANARY_FAILURES": policy},
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), ["1", "1", policy])

    def test_solo_mode_propagates_from_environment_or_dotenv(self) -> None:
        result = self._run_runner(single_node_only="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.mode_log.read_text(encoding="utf-8").strip(), "1")
        self.assertEqual(
            self.benchmark_log.read_text(encoding="utf-8").splitlines()[-1], "1"
        )

        result = self._run_runner(dotenv_mode="1", single_node_only="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.mode_log.read_text(encoding="utf-8").strip(), "0")

    def test_invalid_mode_and_dual_config_fail_before_preflight(self) -> None:
        for options in (
            {"single_node_only": ""},
            {"single_node_only": "false"},
            {"single_node_only": "1", "campaign_configs": "tp2"},
            {"single_node_only": "1", "purge_worker": "1"},
        ):
            with self.subTest(options=options):
                self.preflight_stage_log.unlink(missing_ok=True)
                result = self._run_runner(**options)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.preflight_stage_log.exists())

if __name__ == "__main__":
    unittest.main()
