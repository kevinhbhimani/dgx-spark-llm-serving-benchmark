"""Statistics across complete interconnect sweeps."""

from __future__ import annotations

import argparse
from itertools import combinations
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
from matplotlib.axes import Axes

from scripts.variance_report import _ci_halfwidth, _welch
from utils.campaign_output import campaign_root_from_input, resolve_campaign_results_dir

RunView = Literal["all", "mean", "individual"]
CurveView = Literal["mean", "individual", "variation"]
METRIC_LABELS = {
    "bw": ("Bus bandwidth (GB/s)", 1.0, "bandwidth"),
    "avg_s": ("Average latency (µs)", 1e6, "latency"),
    "min_s": ("Minimum latency (µs)", 1e6, "minimum_latency"),
}
PERCENT_PER_UNIT = 100.0


def add_run_view_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--runs", choices=("all", "mean", "individual"), default="all",
        help="plot means with min–max bands, individual runs, or both with variation reports (default)",
    )


def measurement_files(inputs: list[str], *patterns: str) -> list[Path]:
    paths: set[Path] = set()
    for value in inputs:
        path = Path(value).expanduser().resolve()
        if path.is_file():
            if not any(path.match(pattern) for pattern in patterns):
                raise ValueError(f"unexpected benchmark CSV: {path}")
            paths.add(path)
        else:
            results = resolve_campaign_results_dir(campaign_root_from_input(path))
            matches = {file.resolve() for pattern in patterns
                       for file in results.glob(pattern) if file.is_file()}
            if not matches and results != path:
                matches = {file.resolve() for pattern in patterns
                           for file in path.glob(pattern) if file.is_file()}
            paths.update(matches)
    return sorted(paths)


def read_measurements(path: Path, required: set[str]) -> pd.DataFrame:
    measurements = pd.read_csv(path)
    if missing := required - set(measurements.columns):
        raise ValueError(f"{path} lacks columns {sorted(missing)}")
    if measurements.empty:
        raise ValueError(f"{path} contains no measurements")
    numeric_columns = ["bytes", "avg_s"]
    if "min_s" in measurements:
        numeric_columns.append("min_s")
    for column in numeric_columns:
        measurements[column] = pd.to_numeric(measurements[column], errors="coerce")
    numeric = measurements[numeric_columns]
    if (not np.isfinite(numeric.to_numpy()).all() or (numeric <= 0).any().any()
            or (measurements["bytes"] >= 1 << 63).any()
            or (measurements["bytes"] % 1 != 0).any()
            or ("min_s" in measurements and (measurements["min_s"] > measurements["avg_s"]).any())):
        raise ValueError(f"{path} contains invalid payload sizes or timings")
    keys = [column for column in ("collective", "bytes") if column in measurements]
    if measurements.duplicated(keys).any():
        raise ValueError(f"{path} contains duplicate measurements for a collective and payload")
    measurements["bytes"] = measurements["bytes"].astype("int64")
    measurements["source"] = str(path)
    return measurements


def summarize_measurements(measurements: pd.DataFrame, groups: list[str]) -> pd.DataFrame:
    metric_columns = [metric for metric in METRIC_LABELS if metric in measurements]
    samples = measurements.melt(
        id_vars=[*groups, "bytes"], value_vars=metric_columns,
        var_name="metric", value_name="value",
    ).dropna(subset=["value"])
    summary = samples.groupby([*groups, "bytes", "metric"], as_index=False).agg(
        runs=("value", "size"), mean=("value", "mean"), minimum=("value", "min"),
        maximum=("value", "max"), stddev=("value", "std"),
    )
    summary["cv_percent"] = PERCENT_PER_UNIT * summary["stddev"] / summary["mean"]
    summary["ci95_half_width"] = [
        _ci_halfwidth(stddev, runs)
        for stddev, runs in zip(summary["stddev"], summary["runs"], strict=True)
    ]
    return summary


def write_repeat_statistics(
    measurements: pd.DataFrame, summary: pd.DataFrame, output: Path, stem: str,
    *, compare_transports: bool = False,
) -> None:
    output.mkdir(parents=True, exist_ok=True)
    summary.to_csv(output / f"{stem}_stats.csv", index=False)
    if not compare_transports:
        return
    columns = ["collective", "bytes", "metric", "first_transport", "second_transport",
               "first_runs", "second_runs", "mean_difference", "ci95_half_width", "excludes_zero"]
    rows: list[tuple[str, int, str, str, str, int, int, float, float, bool]] = []
    for (collective, size), group in measurements.groupby(["collective", "bytes"]):
        verified = group[group["transport"].str.fullmatch(r"roce|tcp(?:-tuned-x[1-9][0-9]*)?")]
        for metric in METRIC_LABELS.keys() & set(verified.columns):
            samples = {
                transport: arm[metric].dropna() for transport, arm in verified.groupby("transport")
            }
            for (first, first_sample), (second, second_sample) in combinations(samples.items(), 2):
                if min(len(first_sample), len(second_sample)) >= 2:
                    difference, half_width = _welch(first_sample, second_sample)
                    rows.append((collective, size, metric, first, second, len(first_sample),
                                 len(second_sample), difference, half_width, abs(difference) > half_width))
    if rows:
        margins = pd.DataFrame.from_records(rows, columns=columns).sort_values(columns[:5])
        margins.to_csv(output / f"{stem}_transport_margins.csv", index=False)


def plot_repeat_curves(
    axis: Axes, measurements: pd.DataFrame, summary: pd.DataFrame,
    metric: str, view: CurveView, *, color: str, marker: str,
    linestyle: str = "-", label: str = "", scale: float | None = None,
) -> None:
    if scale is None:
        scale = METRIC_LABELS[metric][1]
    summary = summary.sort_values("bytes")
    if view == "individual":
        runs = list(measurements.dropna(subset=[metric]).groupby("source"))
        for index, (_, run) in enumerate(runs):
            run = run.sort_values("bytes")
            axis.plot(run["bytes"], run[metric] * scale, color=color, marker=marker,
                      linestyle=linestyle, markersize=2.6, linewidth=1.1,
                      alpha=0.55 if len(runs) > 1 else 1.0, label=label if index == 0 else "")
    elif view == "variation":
        axis.plot(summary["bytes"], summary["cv_percent"], color=color, marker=marker,
                  linestyle=linestyle, markersize=2.6, linewidth=1.1, label=label)
    else:
        axis.plot(summary["bytes"], summary["mean"] * scale, color=color, marker=marker,
                  linestyle=linestyle, markersize=2.6, linewidth=1.1, label=label)
        axis.fill_between(summary["bytes"], summary["minimum"] * scale,
                          summary["maximum"] * scale, color=color, alpha=0.15, linewidth=0)
