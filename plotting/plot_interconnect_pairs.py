#!/usr/bin/env python3
"""Plot pairwise bandwidth and latency from interconnect sweeps."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Literal

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.artist import Artist
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from interconnect_stats import (
    METRIC_LABELS,
    PERCENT_PER_UNIT,
    CurveView,
    add_run_view_argument,
    plot_repeat_curves,
    summarize_measurements,
    write_repeat_statistics,
)
from message_sizes import add_message_sizes_argument, select_message_sizes, set_message_size_axis
from plot_interconnect import FOOTNOTE_FONT_SIZE, INTERCONNECT_FIGURE_WIDTH_INCHES, LINE_RATE_GBPS, load
from plot_results import PANEL_H, save, set_rc
from utils.campaign_output import resolve_campaign_output_path

NODE_LABELS: dict[str, str] = {
    "10.65.0.129": "gx10-00",
    "10.65.0.130": "gx10-01",
    "10.65.0.131": "gx10-02",
    "10.65.0.132": "gx10-03¹",
}
PAIR_COLORS = ("#0072B2", "#D55E00", "#009E73", "#CC79A7", "#56B4E9", "#E69F00")
PAIR_MARKERS = ("o", "s", "^", "D", "v", "P")
DELL_NODE_IP = "10.65.0.132"
AXIS_PADDING = 1.1
PANELS = {
    "pairwise_comparison": (("allreduce", "bw", "All-reduce"), ("sendrecv", "bw", "Send/recv")),
    "pairwise_latency": (("allreduce", "avg_s", "Average"), ("allreduce", "min_s", "Minimum")),
    "pairwise_sendrecv_latency": (("sendrecv", "avg_s", "Average"), ("sendrecv", "min_s", "Minimum")),
}


def load_pairs(directory: Path) -> pd.DataFrame:
    pair_directories = sorted({path.parent for path in directory.rglob("interconnect_extra_*.csv")})
    if not pair_directories:
        raise ValueError(f"no pairwise interconnect CSVs found under {directory}")
    frames: list[pd.DataFrame] = []
    pairs: set[str] = set()
    for pair_directory in pair_directories:
        pair = pair_directory.name
        addresses = pair.split("--")
        if len(addresses) != 2 or addresses[0] == addresses[1]:
            raise ValueError(f"expected an IP--IP pair directory: {pair_directory}")
        if pair in pairs:
            raise ValueError(f"pair {pair} occurs in multiple directories. Select one campaign.")
        measurements = load([str(pair_directory)])
        if set(measurements["collective"]) != {"allreduce", "sendrecv"} or "min_s" not in measurements:
            raise ValueError(f"{pair_directory} requires allreduce and sendrecv rows with minimum latency")
        measurements["pair"] = pair
        frames.append(measurements)
        pairs.add(pair)
    if len(pairs) > len(PAIR_COLORS):
        raise ValueError("pair overlays support up to six pairs")
    measurements = pd.concat(frames, ignore_index=True)
    if measurements["transport"].nunique() != 1:
        raise ValueError("pair overlays require one transport across all pairs")
    return measurements


def fig_pair_overlays(
    measurements: pd.DataFrame, summary: pd.DataFrame, out: str, formats: list[str],
    figure_name: str, view: CurveView, *, is_relative: bool, y_scale: Literal["log", "linear"],
) -> None:
    panels = PANELS[figure_name]
    is_bandwidth = figure_name == "pairwise_comparison"
    quantity = "Bandwidth" if is_bandwidth else "Latency"
    if view == "variation":
        y_label = f"{quantity} CV (%)"
        figure_name += "_cv"
    elif is_relative:
        y_label = "Deviation from pair median (%)"
        figure_name += "_relative"
    else:
        y_label = METRIC_LABELS["bw"][0] if is_bandwidth else "Latency (µs)"
        if y_scale == "linear":
            figure_name += "_linear"
    if view == "individual":
        figure_name += "_runs"
    panel_keys = {(primitive, metric) for primitive, metric, _ in panels}
    if is_relative:
        comparable = summary.duplicated(["collective", "metric", "bytes"], keep=False)
        summary = summary[comparable]
        available = summary[["collective", "metric"]]
        if not panel_keys.intersection(available.itertuples(index=False, name=None)):
            return
    figure, axes = plt.subplots(
        1, 2, figsize=(INTERCONNECT_FIGURE_WIDTH_INCHES * 2, PANEL_H),
        sharey=True, constrained_layout=False,
    )
    minimum_value = float("inf")
    maximum_value = float("-inf")
    pairs = sorted(measurements["pair"].unique())
    panel_rows = summary[["collective", "metric"]].apply(tuple, axis=1).isin(panel_keys)
    message_sizes = sorted(summary.loc[panel_rows, "bytes"].unique())
    for axis, (primitive, metric, title) in zip(axes, panels, strict=True):
        values = measurements[measurements["collective"] == primitive].copy()
        panel = summary[(summary["collective"] == primitive) & (summary["metric"] == metric)].copy()
        scale = METRIC_LABELS[metric][1]
        if is_relative:
            medians = panel.groupby("bytes")["mean"].median()
            values = values[values["bytes"].isin(medians.index)].copy()
            values[metric] = (values[metric] / values["bytes"].map(medians) - 1) * PERCENT_PER_UNIT
            for column in ("mean", "minimum", "maximum"):
                panel[column] = (panel[column] / panel["bytes"].map(medians) - 1) * PERCENT_PER_UNIT
            scale = 1.0
        if not panel.empty:
            minimum_value = min(minimum_value, float(panel["minimum"].min()) * scale)
            maximum_value = max(maximum_value, float(panel["maximum"].max()) * scale)
        for index, pair in enumerate(pairs):
            pair_summary = panel[panel["pair"] == pair]
            if pair_summary.empty:
                continue
            label = " ↔ ".join(NODE_LABELS.get(address, address) for address in pair.split("--"))
            plot_repeat_curves(
                axis, values[values["pair"] == pair], pair_summary, metric, view,
                color=PAIR_COLORS[index], marker=PAIR_MARKERS[index], label=label, scale=scale,
            )
        if not is_bandwidth:
            primitive_name = "All-reduce" if primitive == "allreduce" else "Send/recv"
            title = f"{primitive_name} {title.lower()}"
        set_message_size_axis(axis, message_sizes)
        axis.set_xlim(message_sizes[0] / AXIS_PADDING, message_sizes[-1] * AXIS_PADDING)
        axis.tick_params(labelsize=6.5)
        axis.set_title(title, fontsize=8)
        axis.set_xlabel("Message size", fontsize=8)
        if is_relative:
            axis.axhline(0, color="0.35", linestyle=":", linewidth=0.9)
        elif view != "variation":
            axis.set_yscale(y_scale)
            if is_bandwidth:
                axis.axhline(LINE_RATE_GBPS, color="0.35", linestyle=":", linewidth=0.9)
                axis.annotate("200 Gb/s line rate (25 GB/s)",
                              xy=(0.04, LINE_RATE_GBPS), xycoords=("axes fraction", "data"),
                              xytext=(0, 2), textcoords="offset points", fontsize=6, color="0.25", va="bottom")
    axes[0].set_ylabel(y_label, fontsize=8)
    if is_relative:
        limit = max(abs(minimum_value), abs(maximum_value)) * AXIS_PADDING or 1.0
        axes[0].set_ylim(-limit, limit)
    elif view == "variation" or y_scale == "linear":
        axes[0].set_ylim(bottom=0)
    else:
        upper_limit = max(maximum_value, LINE_RATE_GBPS) if is_bandwidth else maximum_value
        axes[0].set_ylim(minimum_value / 2, upper_limit * 2)
    legend: dict[str, Artist] = {}
    for axis in axes:
        handles, labels = axis.get_legend_handles_labels()
        legend.update(zip(labels, handles, strict=True))
    figure.legend(legend.values(), legend.keys(), fontsize=5.8, ncol=3, frameon=False,
                  loc="upper center", bbox_to_anchor=(0.5, 0.99))
    if any(DELL_NODE_IP in pair.split("--") for pair in pairs):
        figure.text(0.1, 0.02, "¹ Dell Spark", fontsize=FOOTNOTE_FONT_SIZE, ha="left", va="bottom")
    figure.subplots_adjust(left=0.1, right=0.99, bottom=0.32, top=0.70, wspace=0.12)
    save(figure, figure_name, out, formats)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory containing pairwise interconnect results")
    parser.add_argument("--out", help="output directory (default: campaign/figs/stats)")
    parser.add_argument("--format", choices=("pdf", "png", "both"), default="both")
    parser.add_argument(
        "--view", choices=("all", "absolute", "relative"), default="all",
        help="plot absolute values, deviation from the pair median, or both (default)",
    )
    parser.add_argument("--y-scale", choices=("log", "linear"), help="scale for absolute measurements (default: log)")
    add_message_sizes_argument(parser)
    add_run_view_argument(parser)
    arguments = parser.parse_args()
    if arguments.view == "relative" and arguments.y_scale == "log":
        parser.error("--view relative requires a linear y-axis")
    directory = arguments.directory.expanduser().resolve()
    output = resolve_campaign_output_path(arguments.out, directory, default_subdir="figs/stats")
    try:
        measurements = select_message_sizes(load_pairs(directory), arguments.sizes)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    summary = summarize_measurements(measurements, ["pair", "collective", "transport"])
    set_rc(200, False)
    formats = ["png", "pdf"] if arguments.format == "both" else [arguments.format]
    views: list[CurveView] = []
    if arguments.runs in ("all", "mean"):
        views.append("mean")
    if arguments.runs in ("all", "individual"):
        views.append("individual")
    for figure_name, panels in PANELS.items():
        for view in views:
            for is_relative in (False, True):
                if arguments.view == "all" or (arguments.view == "relative") == is_relative:
                    fig_pair_overlays(
                        measurements, summary, str(output), formats, figure_name, view,
                        is_relative=is_relative, y_scale="linear" if is_relative else arguments.y_scale or "log",
                    )
        panel_keys = {(primitive, metric) for primitive, metric, _ in panels}
        varied = summary.loc[summary["cv_percent"].notna(), ["collective", "metric"]]
        if arguments.runs == "all" and panel_keys.intersection(varied.itertuples(index=False, name=None)):
            fig_pair_overlays(
                measurements, summary, str(output), formats, figure_name, "variation",
                is_relative=False, y_scale="linear",
            )
    if arguments.runs == "all":
        write_repeat_statistics(measurements, summary, output, "pairwise")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
