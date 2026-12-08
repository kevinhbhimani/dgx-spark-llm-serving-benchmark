#!/usr/bin/env python3
"""Plot Ray all-reduce bandwidth and latency for one node group."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
from zipfile import BadZipFile, ZipFile

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from interconnect_stats import add_run_view_argument, measurement_files, read_measurements
from message_sizes import add_message_sizes_argument, select_message_sizes
from plot_interconnect import plot_transport_measurements
from plot_results import set_rc
from utils.campaign_output import resolve_campaign_output_path

LEGACY_NODE_COUNT = 4
REQUIRED = {"bytes", "avg_s"}
RANK_ORDER = re.compile(r"^\[microbench\] all-reduce nodes in rank order: (.+)$", re.MULTILINE)


def read_diagnostics(path: Path) -> str:
    log_name = f"{path.stem}_nccl.log"
    for directory in (path.parent.parent / "logs", path.parent / "logs", path.parent):
        log_path = directory / log_name
        if log_path.is_file():
            return log_path.read_text(encoding="utf-8", errors="replace")
        archive_path = log_path.with_suffix(".log.zip")
        if archive_path.is_file():
            with ZipFile(archive_path) as archive:
                return archive.read(log_name).decode("utf-8", errors="replace")
    return ""


def load(inputs: list[str]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    node_groups: set[frozenset[str]] = set()
    node_counts: set[int] = set()
    has_assumed_count = False
    for path in measurement_files(inputs, "allreduce_ray_*.csv", "allreduce_subset_*.csv"):
        measurements = read_measurements(path, REQUIRED)
        diagnostics = read_diagnostics(path)
        match = RANK_ORDER.search(diagnostics)
        if match:
            node_ips = match[1].split()
            if len(set(node_ips)) != len(node_ips) or len(node_ips) < 2:
                raise ValueError(f"{path} has invalid rank addresses")
            node_groups.add(frozenset(node_ips))
            node_count = len(node_ips)
        elif path.name.startswith("allreduce_subset_"):
            raise ValueError(f"{path} requires its NCCL log to identify the rank count")
        else:
            node_count = LEGACY_NODE_COUNT
            has_assumed_count = True
        node_counts.add(node_count)
        has_rdma = "via NET/IB" in diagnostics
        has_socket = "via NET/Socket" in diagnostics
        measurements["transport"] = (
            "mixed" if has_rdma and has_socket else "roce" if has_rdma
            else "tcp" if has_socket else "unknown"
        )
        measurements["collective"] = "allreduce"
        measurements["bw"] = measurements["bytes"] / measurements["avg_s"] / 1e9 * 2 * (node_count - 1) / node_count
        frames.append(measurements)
    if len(node_groups) > 1 or len(node_counts) > 1:
        raise ValueError("all-reduce overlays require one node group. Select CSVs for the same nodes.")
    if not frames:
        return pd.DataFrame()
    measurements = pd.concat(frames, ignore_index=True)
    measurements.attrs["node_count"] = node_counts.pop()
    measurements.attrs["has_assumed_count"] = has_assumed_count
    return measurements


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", help="campaign directories, result directories, or all-reduce CSVs")
    parser.add_argument("--out", help="output directory (default: first campaign/figs/stats)")
    parser.add_argument("--format", default="both", choices=("pdf", "png", "both"))
    parser.add_argument("--serif", action="store_true")
    parser.add_argument("--title", help="node-group caption above the legend")
    parser.add_argument("--footnote", help="hardware annotation below the plot")
    add_message_sizes_argument(parser)
    add_run_view_argument(parser)
    arguments = parser.parse_args()
    output = resolve_campaign_output_path(arguments.out, arguments.inputs[0], default_subdir="figs/stats")
    try:
        measurements = select_message_sizes(load(arguments.inputs), arguments.sizes)
    except (OSError, ValueError, BadZipFile, KeyError) as error:
        parser.error(str(error))
    if measurements.empty:
        print("no all-reduce CSVs found; run scripts/ray_allreduce_bench.sh")
        return 0
    node_count = measurements.attrs["node_count"]
    has_assumed_count = measurements.attrs["has_assumed_count"]
    footnote = arguments.footnote
    if has_assumed_count:
        assumption = f"{LEGACY_NODE_COUNT} ranks assumed for CSVs without rank logs."
        footnote = f"{footnote} {assumption}" if footnote else assumption
    stem = "allreduce_four_nodes" if node_count == 4 else f"allreduce_{node_count}_nodes"
    set_rc(200, arguments.serif)
    formats = ["png", "pdf"] if arguments.format == "both" else [arguments.format]
    plot_transport_measurements(
        measurements, output, formats, stem, run_view=arguments.runs,
        title=arguments.title, footnote=footnote,
        collective_labels={"allreduce": f"all-reduce ({node_count} ranks)"},
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
