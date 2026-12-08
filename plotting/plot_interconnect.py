#!/usr/bin/env python3
"""Plot two-node interconnect bandwidth and latency by transport and primitive."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from interconnect_stats import (
    METRIC_LABELS,
    CurveView,
    RunView,
    add_run_view_argument,
    measurement_files,
    plot_repeat_curves,
    read_measurements,
    summarize_measurements,
    write_repeat_statistics,
)
from message_sizes import add_message_sizes_argument, select_message_sizes, set_message_size_axis
from plot_results import save, set_rc
from utils.campaign_output import resolve_campaign_output_path

TRANSPORT_STYLE = {
    "tcp": dict(color="#0072B2", label="TCP sockets"),
    "roce": dict(color="#D55E00", label="RoCE / RDMA"),
}
COLLECTIVE_STYLE = {
    "allreduce": dict(linestyle="-", marker="o", label="all-reduce (TP)"),
    "sendrecv": dict(linestyle="--", marker="s", label="send/recv (PP)"),
}
LINE_RATE_GBPS = 25.0
INTERCONNECT_FIGURE_WIDTH_INCHES = 4.8
INTERCONNECT_FIGURE_ASPECT_RATIO = 3.0
TITLE_HEIGHT_INCHES = 0.20
FOOTNOTE_HEIGHT_INCHES = 0.12
TITLE_FONT_SIZE = 7.0
FOOTNOTE_FONT_SIZE = 5.0
REQUIRED = {"collective", "transport", "bytes", "avg_s"}


def _style(transport: str) -> dict[str, str]:
    return TRANSPORT_STYLE.get(transport, dict(color="0.45", label=transport))


def load(inputs: list[str]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for path in measurement_files(inputs, "interconnect_extra_*.csv"):
        measurements = read_measurements(path, REQUIRED)
        if (not set(measurements["collective"]).issubset(COLLECTIVE_STYLE)
                or measurements["transport"].isna().any()
                or measurements["transport"].nunique() != 1):
            raise ValueError(f"{path} requires supported collectives and one transport")
        measurements["bw"] = measurements["bytes"] / measurements["avg_s"] / 1e9
        frames.append(measurements)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def plot_transport_metric(
    measurements: pd.DataFrame, summary: pd.DataFrame, metric: str, view: CurveView,
    output: str, formats: list[str], stem: str, *,
    collective_labels: dict[str, str], title: str | None, footnote: str | None,
) -> None:
    transports = sorted(summary["transport"].unique(), key=lambda transport: (transport != "roce", transport))
    collectives = [collective for collective in collective_labels if collective in set(summary["collective"])]
    content_height = INTERCONNECT_FIGURE_WIDTH_INCHES / INTERCONNECT_FIGURE_ASPECT_RATIO
    footnote_height = FOOTNOTE_HEIGHT_INCHES if footnote else 0.0
    figure_height = content_height + footnote_height + (TITLE_HEIGHT_INCHES if title else 0.0)
    figure, axis = plt.subplots(
        figsize=(INTERCONNECT_FIGURE_WIDTH_INCHES, figure_height), constrained_layout=False,
    )
    for (transport, collective), group in summary.groupby(["transport", "collective"]):
        values = measurements[(measurements["transport"] == transport)
                              & (measurements["collective"] == collective)]
        plot_repeat_curves(
            axis, values, group, metric, view, color=_style(transport)["color"],
            marker=COLLECTIVE_STYLE[collective]["marker"],
            linestyle=COLLECTIVE_STYLE[collective]["linestyle"],
        )

    metric_label, scale, _ = METRIC_LABELS[metric]
    if view == "variation":
        axis.set_ylim(bottom=0)
        axis.set_ylabel(f"{metric_label.split(' (')[0]} CV (%)", fontsize=8)
    else:
        axis.set_yscale("log")
        axis.set_ylabel(metric_label, fontsize=8)
        lower_limit = float(summary["minimum"].min()) * scale / 2
        upper_limit = float(summary["maximum"].max()) * scale
        if metric == "bw":
            lower_limit = min(1e-3, lower_limit)
            upper_limit = max(upper_limit, LINE_RATE_GBPS)
            axis.axhline(LINE_RATE_GBPS, color="0.35", linestyle=":", linewidth=0.9)
            axis.annotate(
                f"200 Gb/s line rate ({LINE_RATE_GBPS:.0f} GB/s)",
                xy=(0.04, LINE_RATE_GBPS), xycoords=("axes fraction", "data"),
                xytext=(0, 2), textcoords="offset points", fontsize=6, color="0.25", va="bottom",
            )
        axis.set_ylim(lower_limit, upper_limit * 2)
    axis.set_xlabel("Message size", fontsize=8)
    set_message_size_axis(axis, summary["bytes"])
    axis.tick_params(labelsize=6.5)
    figure.subplots_adjust(
        left=0.2, right=0.98,
        bottom=(content_height * 0.42 + footnote_height) / figure_height,
        top=(content_height * 0.76 + footnote_height) / figure_height,
    )
    handles = [Line2D([], [], color=_style(transport)["color"], label=_style(transport)["label"])
               for transport in transports]
    handles.extend(Line2D(
        [], [], color="0.35", linestyle=COLLECTIVE_STYLE[collective]["linestyle"],
        marker=COLLECTIVE_STYLE[collective]["marker"], markersize=3,
        label=collective_labels[collective],
    ) for collective in collectives)
    figure.legend(
        handles=handles, fontsize=5.8, ncol=4, frameon=False, loc="upper center",
        bbox_to_anchor=(0.5, (content_height * 0.98 + footnote_height) / figure_height),
    )
    if title:
        figure.text(0.5, 1.0 - TITLE_HEIGHT_INCHES / figure_height / 2,
                    title, fontsize=TITLE_FONT_SIZE, ha="center", va="center")
    if footnote:
        figure.text(0.2, FOOTNOTE_HEIGHT_INCHES / figure_height / 2,
                    footnote, fontsize=FOOTNOTE_FONT_SIZE, ha="left", va="center")
    save(figure, stem, output, formats)


def plot_transport_measurements(
    measurements: pd.DataFrame, output: Path, formats: list[str], stem: str, *,
    run_view: RunView, title: str | None, footnote: str | None,
    collective_labels: dict[str, str] | None = None,
) -> None:
    if collective_labels is None:
        collective_labels = {name: style["label"] for name, style in COLLECTIVE_STYLE.items()}
    summary = summarize_measurements(measurements, ["collective", "transport"])
    for metric, (_, _, metric_name) in METRIC_LABELS.items():
        metric_summary = summary[summary["metric"] == metric]
        if metric_summary.empty:
            continue
        metric_stem = stem if metric == "bw" else f"{stem}_{metric_name}"
        views: list[tuple[CurveView, str, pd.DataFrame]] = []
        if run_view in ("all", "mean"):
            views.append(("mean", metric_stem, metric_summary))
        if run_view in ("all", "individual"):
            views.append(("individual", f"{metric_stem}_runs", metric_summary))
        if run_view == "all" and metric_summary["cv_percent"].notna().any():
            views.append(("variation", f"{stem}_{metric_name}_cv", metric_summary))
        for view, figure_stem, statistics in views:
            plot_transport_metric(
                measurements, statistics, metric, view, str(output), formats, figure_stem,
                collective_labels=collective_labels, title=title, footnote=footnote,
            )

    if run_view == "all":
        write_repeat_statistics(measurements, summary, output, stem, compare_transports=True)
    if run_view in ("all", "mean"):
        table: list[str] = []
        if title:
            table.extend([title, ""])
        table.extend([
            "| primitive | transport | runs per size | latency @ smallest (µs) | bandwidth @ largest (GB/s) |",
            "|---|---|--:|--:|--:|",
        ])
        for (collective, transport), group in summary.groupby(["collective", "transport"]):
            latencies = group[group["metric"] == "avg_s"].sort_values("bytes")
            bandwidths = group[group["metric"] == "bw"].sort_values("bytes")
            least, most = bandwidths["runs"].min(), bandwidths["runs"].max()
            counts = str(most) if least == most else f"{least}–{most}"
            table.append(
                f"| {collective} | {_style(transport)['label']} | {counts} | "
                f"{latencies.iloc[0]['mean'] * 1e6:.1f} | {bandwidths.iloc[-1]['mean']:.2f} |"
            )
        if footnote:
            table.extend(["", footnote])
        (output / f"{stem}_table.md").write_text("\n".join(table) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", help="campaign directories, result directories, or interconnect CSVs")
    parser.add_argument("--out", help="output directory (default: first campaign/figs/stats)")
    parser.add_argument("--format", default="both", choices=("pdf", "png", "both"))
    parser.add_argument("--serif", action="store_true")
    parser.add_argument("--title", help="node-pair caption above the legend")
    parser.add_argument("--footnote", help="hardware annotation below the plot")
    add_message_sizes_argument(parser)
    add_run_view_argument(parser)
    arguments = parser.parse_args()
    output = resolve_campaign_output_path(arguments.out, arguments.inputs[0], default_subdir="figs/stats")
    try:
        measurements = select_message_sizes(load(arguments.inputs), arguments.sizes)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if measurements.empty:
        print("no interconnect_extra_*.csv found; run scripts/interconnect_extra_bench.sh")
        return 0
    set_rc(200, arguments.serif)
    formats = ["png", "pdf"] if arguments.format == "both" else [arguments.format]
    plot_transport_measurements(
        measurements, output, formats, "interconnect", run_view=arguments.runs,
        title=arguments.title, footnote=arguments.footnote,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
