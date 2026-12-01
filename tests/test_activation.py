from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest
import venv


ROOT = Path(__file__).resolve().parents[1]


class TerminalActivationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="terminal activation ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "scripts").mkdir()
        for name in ("activate.sh", "connectx_env.sh", "load_env.sh", "runtime_defaults.sh"):
            shutil.copy2(ROOT / "scripts" / name, self.root / "scripts" / name)
        venv.EnvBuilder(with_pip=False, symlinks=True).create(self.root / ".venv")
        (self.root / ".offline-runtime.env").write_text(
            "export VLLM_IMAGE=installed-image\nexport RAY_VERSION=2.56.1\n", encoding="utf-8",
        )
        (self.root / ".env").write_text(
            f"HF_CACHE={shlex.quote(str(self.root / 'model cache'))}\nCX_IFACE=vendor0\n",
            encoding="utf-8",
        )

    def test_one_source_loads_the_client_and_node_settings_without_changing_shell_options(self) -> None:
        result = subprocess.run(
            ["bash", "-c", 'set -eu; original_flags=$-; source "$1/scripts/activate.sh"; '
             'source "$1/scripts/activate.sh"; [[ "$-" == "$original_flags" ]]; '
             'printf "%s\\n" "$PYTHON" "$VIRTUAL_ENV" "$PYTHONNOUSERSITE" '
             '"$VLLM_IMAGE" "$RAY_VERSION" "$HF_HUB_CACHE" "$NCCL_SOCKET_IFNAME" "$PATH"',
             "activation-test", str(self.root)],
            cwd="/tmp", env={"PATH": os.defpath, "HOME": str(self.root)},
            capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        values = result.stdout.splitlines()
        self.assertEqual(values[:-1], [
            str(self.root / ".venv/bin/python"), str(self.root / ".venv"), "1",
            "installed-image", "2.56.1", str(self.root / "model cache/hub"), "vendor0",
        ])
        self.assertEqual(values[-1].split(os.pathsep).count(str(self.root / ".venv/bin")), 1)

    def test_execution_requests_sourcing(self) -> None:
        result = subprocess.run(
            ["bash", str(self.root / "scripts/activate.sh")],
            capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("use: source scripts/activate.sh", result.stderr)

    def test_missing_client_environment_returns_failure(self) -> None:
        (self.root / ".venv/bin/activate").rename(self.root / ".venv/bin/activate.saved")
        result = subprocess.run(
            ["bash", "-c", 'source "$1/scripts/activate.sh"', "activation-test", str(self.root)],
            capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing client virtual environment", result.stderr)


if __name__ == "__main__":
    unittest.main()
