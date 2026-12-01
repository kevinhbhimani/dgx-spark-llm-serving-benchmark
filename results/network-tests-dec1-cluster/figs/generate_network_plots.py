"""Regenerate the December 1 network figures through repository plotters."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
RESULT_ROOT = Path(__file__).resolve().parents[1]
FIGURE_ROOT = Path(__file__).resolve().parent
NODE_LABELS: dict[str, str] = {
    "10.65.0.129": "gx10-00",
    "10.65.0.130": "gx10-01",
    "10.65.0.131": "gx10-02",
    "10.65.0.132": "gx10-03",
}


def source_hashes() -> dict[str, str]:
    return {
        str(path.relative_to(RESULT_ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(RESULT_ROOT.glob("benchmark-*/**/*"))
        if path.is_file() and path.suffix in {".csv", ".log"}
    }


def main() -> None:
    expected_hashes = json.loads((FIGURE_ROOT / "analysis.json").read_text())["input_sha256"]
    if source_hashes() != expected_hashes:
        raise ValueError("source CSVs or logs differ from the recorded analysis")
    environment = os.environ | {"MPLCONFIGDIR": "/tmp/dgx-network-dec1-matplotlib"}
    pair_script = REPOSITORY_ROOT / "plotting/plot_interconnect.py"
    group_script = REPOSITORY_ROOT / "plotting/plot_allreduce_four_nodes.py"
    commands: list[list[str]] = []
    pair_directories = sorted((RESULT_ROOT / "benchmark-2026-12-01-001/results/pairs").iterdir())
    for directory in pair_directories:
        addresses = directory.name.split("--")
        labels = [NODE_LABELS[address] + ("¹" if address == "10.65.0.132" else "")
                  for address in addresses]
        command = [sys.executable, str(pair_script), str(directory), "--out",
                   str(FIGURE_ROOT / "pairs" / directory.name), "--format", "both",
                   "--title", " ↔ ".join(labels)]
        if "10.65.0.132" in addresses:
            command.extend(["--footnote", "¹ Dell Spark"])
        subprocess.run(command, check=True, cwd=REPOSITORY_ROOT, env=environment)
        commands.append(command)
    command = [sys.executable, str(group_script),
               str(RESULT_ROOT / "benchmark-2026-12-01-002"), "--out", str(FIGURE_ROOT),
               "--format", "both", "--title", "gx10-00, gx10-01, gx10-02, gx10-03¹",
               "--footnote", "¹ Dell Spark"]
    subprocess.run(command, check=True, cwd=REPOSITORY_ROOT, env=environment)
    commands.append(command)
    if source_hashes() != expected_hashes:
        raise RuntimeError("source CSVs or logs changed while plotting")
    manifest = {
        "plotting_source_sha256": {
            str(path.relative_to(REPOSITORY_ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (pair_script, group_script, Path(__file__).resolve())
        },
        "node_labels": NODE_LABELS,
        "hardware_footnotes": {"gx10-03": "Dell Spark"},
        "commands": commands,
        "input_sha256": expected_hashes,
    }
    (FIGURE_ROOT / "plot_interconnect_run.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print("Regenerated seven figures through repository plotters; raw CSV/log hashes are unchanged.")


if __name__ == "__main__":
    main()
