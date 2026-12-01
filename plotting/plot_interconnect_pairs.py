#!/usr/bin/env python3
"""Plot pairwise bandwidth and all-reduce latency from interconnect CSVs."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.artist import Artist
from matplotlib.ticker import FuncFormatter, NullFormatter
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plot_interconnect import (
    FOOTNOTE_FONT_SIZE,
    INTERCONNECT_FIGURE_WIDTH_INCHES,
    LINE_RATE_GBPS,
    _bytes_fmt,
    load,
)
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
MESSAGE_TICKS = tuple(2 ** exponent for exponent in (3, 7, 11, 15, 19, 23, 27, 30))
MICROSECONDS_PER_SECOND = 1e6
DELL_NODE_IP = "10.65.0.132"


def load_pairs(directory: Path) -> dict[str, pd.DataFrame]:
    pair_directories = sorted({path.parent for path in directory.rglob("interconnect_extra_*.csv")})
    if not pair_directories:
        raise ValueError(f"no pairwise interconnect CSVs found under {directory}")
    pairs: dict[str, pd.DataFrame] = {}
    transports: set[str] = set()
    for pair_directory in pair_directories:
        pair = pair_directory.name
        addresses = pair.split("--")
        if len(addresses) != 2 or addresses[0] == addresses[1]:
            raise ValueError(f"expected an IP--IP pair directory: {pair_directory}")
        if pair in pairs:
            raise ValueError(f"pair {pair} occurs in multiple directories; select one campaign")
        measurements = load([str(pair_directory)])
        if "min_s" not in measurements:
            raise ValueError(f"{pair_directory} lacks min_s")
        measurements["min_s"] = pd.to_numeric(measurements["min_s"], errors="coerce")
        numeric = measurements[["bytes", "avg_s", "min_s", "bw"]]
        if (not np.isfinite(numeric.to_numpy()).all() or (numeric <= 0).any().any()
                or (measurements["min_s"] > measurements["avg_s"]).any()):
            raise ValueError(f"{pair_directory} contains invalid timings or bandwidth")
        if set(measurements["collective"]) != {"allreduce", "sendrecv"}:
            raise ValueError(f"{pair_directory} requires allreduce and sendrecv rows")
        transports.update(str(value) for value in measurements["transport"].unique())
        pairs[pair] = measurements.groupby(
            ["collective", "transport", "bytes"], as_index=False
        ).agg(avg_s=("avg_s", "mean"), min_s=("min_s", "mean"), bw=("bw", "mean"))
    if len(transports) != 1:
        raise ValueError("pair overlays require one transport across all pairs")
    if len(pairs) > len(PAIR_COLORS):
        raise ValueError("pair overlays support up to six pairs")
    return pairs


def fig_pair_overlays(
    pairs: dict[str, pd.DataFrame], out: str, formats: list[str], *, is_latency: bool
) -> None:
    columns = ("avg_s", "min_s") if is_latency else ("bw", "bw")
    primitives = ("allreduce", "allreduce") if is_latency else ("allreduce", "sendrecv")
    titles = ("All-reduce: average", "All-reduce: minimum") if is_latency else ("All-reduce", "Send/recv")
    vertical_scale = MICROSECONDS_PER_SECOND if is_latency else 1.0
    y_label = "All-reduce latency (µs)" if is_latency else "Bus bandwidth (GB/s)"
    figure_name = "pairwise_latency" if is_latency else "pairwise_comparison"
    figure, axes = plt.subplots(
        1, 2, figsize=(INTERCONNECT_FIGURE_WIDTH_INCHES * 2, PANEL_H),
        sharey=True, constrained_layout=False,
    )
    minimum_value = float("inf")
    maximum_value = 0.0
    minimum_bytes = float("inf")
    maximum_bytes = 0.0
    for index, (pair, measurements) in enumerate(pairs.items()):
        addresses = pair.split("--")
        label = " ↔ ".join(NODE_LABELS.get(address, address) for address in addresses)
        for axis, primitive, column in zip(axes, primitives, columns, strict=True):
            selected = measurements.loc[measurements["collective"] == primitive].sort_values("bytes")
            values = selected[column] * vertical_scale
            minimum_value = min(minimum_value, float(values.min()))
            maximum_value = max(maximum_value, float(values.max()))
            minimum_bytes = min(minimum_bytes, float(selected["bytes"].min()))
            maximum_bytes = max(maximum_bytes, float(selected["bytes"].max()))
            axis.plot(selected["bytes"], values, color=PAIR_COLORS[index],
                      marker=PAIR_MARKERS[index], markersize=2.6, linewidth=1.1, label=label)
    for axis, title in zip(axes, titles, strict=True):
        axis.set_xscale("log", base=2)
        axis.set_yscale("log")
        axis.set_xticks([value for value in MESSAGE_TICKS if minimum_bytes <= value <= maximum_bytes])
        axis.xaxis.set_major_formatter(FuncFormatter(_bytes_fmt))
        axis.xaxis.set_minor_formatter(NullFormatter())
        axis.tick_params(labelsize=6.5)
        plt.setp(axis.get_xticklabels(), rotation=30, ha="right")
        axis.set_xlim(minimum_bytes / 1.1, maximum_bytes * 1.1)
        axis.set_title(title, fontsize=8)
        axis.set_xlabel("Message size", fontsize=8)
        if not is_latency:
            axis.axhline(LINE_RATE_GBPS, color="0.35", linestyle=":", linewidth=0.9)
            axis.annotate("200 Gb/s line rate (25 GB/s)",
                          xy=(minimum_bytes * 2, LINE_RATE_GBPS), xytext=(0, -8),
                          textcoords="offset points", fontsize=6, color="0.25", va="top")
    axes[0].set_ylabel(y_label, fontsize=8)
    upper_limit = maximum_value if is_latency else max(maximum_value, LINE_RATE_GBPS)
    axes[0].set_ylim(minimum_value / 2, upper_limit * 2)
    handles: list[Artist]
    handles, labels = axes[0].get_legend_handles_labels()
    figure.legend(handles, labels, fontsize=5.8, ncol=3, frameon=False,
                  loc="upper center", bbox_to_anchor=(0.5, 0.99))
    if any(DELL_NODE_IP in pair.split("--") for pair in pairs):
        figure.text(0.1, 0.02, "¹ Dell Spark", fontsize=FOOTNOTE_FONT_SIZE,
                    ha="left", va="bottom")
    figure.subplots_adjust(left=0.1, right=0.99, bottom=0.32, top=0.70, wspace=0.12)
    save(figure, figure_name, out, formats)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory containing pairwise interconnect results")
    parser.add_argument("--out", help="output directory (default: campaign/figs/stats)")
    parser.add_argument("--format", choices=("pdf", "png", "both"), default="both")
    args = parser.parse_args()
    directory = args.directory.expanduser().resolve()
    if not directory.is_dir():
        parser.error(f"input directory does not exist: {directory}")
    output = resolve_campaign_output_path(args.out, directory, default_subdir="figs/stats")
    try:
        pairs = load_pairs(directory)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    set_rc(200, False)
    formats = ["png", "pdf"] if args.format == "both" else [args.format]
    fig_pair_overlays(pairs, str(output), formats, is_latency=False)
    fig_pair_overlays(pairs, str(output), formats, is_latency=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
