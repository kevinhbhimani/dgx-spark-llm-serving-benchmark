#!/usr/bin/env python3
"""Four-node all-reduce figure: bandwidth by transport.

Reads four-rank allreduce_ray_*.csv files written by
scripts/ray_allreduce_bench.sh (columns: bytes, avg_s, min_s, ...).
Transport comes from matching logs/*_nccl.log channel evidence.
Bus bandwidth is bytes/avg_s multiplied by 2(4-1)/4.
Pass several result directories
to overlay transports, for example the RDMA campaign and the TCP ablation:

    python plotting/plot_allreduce_four_nodes.py 'results/<rdma-campaign-dir>' \
        'results/<tcp-campaign-dir>'

The shaded band is min-max across repeated runs.
Use --title for the node-group caption and --footnote for hardware annotations.
"""
from __future__ import annotations
import argparse
import glob
import os
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.lines import Line2D
from matplotlib.ticker import FuncFormatter, NullFormatter

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from utils.campaign_output import (
    campaign_root_from_input,
    resolve_campaign_output_path,
    resolve_campaign_results_dir,
)
from plot_results import save, set_rc

# Okabe-Ito pair (CVD-safe); same hues as the PMBS26 interconnect figure.
TRANSPORT_STYLE = {
    "tcp":  dict(color="#0072B2", label="TCP sockets"),
    "roce": dict(color="#D55E00", label="RoCE / RDMA"),
}
COLLECTIVE_STYLE = {
    "allreduce": dict(linestyle="-", marker="o", label="all-reduce (4 Sparks)"),
}
ALLREDUCE_NODE_COUNT: int = 4
# ConnectX-7 on DGX Spark: 200 Gb/s per node.
LINE_RATE_GBPS = 25.0
INTERCONNECT_FIGURE_WIDTH_INCHES: float = 4.8
INTERCONNECT_FIGURE_ASPECT_RATIO: float = 3.0
TITLE_HEIGHT_INCHES: float = 0.20
FOOTNOTE_HEIGHT_INCHES: float = 0.12
TITLE_FONT_SIZE: float = 7.0
FOOTNOTE_FONT_SIZE: float = 5.0
REQUIRED = {"bytes", "avg_s"}


def _bytes_fmt(value: float, _: int | None) -> str:
    for unit, div in (("GiB", 2 ** 30), ("MiB", 2 ** 20), ("KiB", 2 ** 10)):
        if value >= div:
            return f"{value / div:g} {unit}"
    return f"{int(value)} B"


def _style(transport: str) -> dict[str, str]:
    return TRANSPORT_STYLE.get(transport, dict(color="0.45", label=str(transport)))


def load(dirs: list[str]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for directory in dirs:
        for path in sorted(glob.glob(os.path.join(directory, "allreduce_ray_*.csv"))):
            frame = pd.read_csv(path)
            if not REQUIRED.issubset(frame.columns):
                sys.exit(f"{path} lacks columns {sorted(REQUIRED - set(frame.columns))}")
            diagnostic_log = Path(directory).parent / "logs" / (Path(path).stem + "_nccl.log")
            nccl_log = diagnostic_log.read_text(encoding="utf-8", errors="replace") if diagnostic_log.is_file() else ""
            has_rdma = "via NET/IB" in nccl_log
            has_socket = "via NET/Socket" in nccl_log
            frame["transport"] = (
                "mixed" if has_rdma and has_socket else "roce" if has_rdma
                else "tcp" if has_socket else "unknown"
            )
            frame["collective"] = "allreduce"
            frames.append(frame)
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    df["bytes"] = pd.to_numeric(df["bytes"], errors="coerce")
    df["avg_s"] = pd.to_numeric(df["avg_s"], errors="coerce")
    if df[["bytes", "avg_s"]].isna().any().any() or (df[["bytes", "avg_s"]] <= 0).any().any():
        sys.exit("all-reduce CSVs contain nonpositive or nonnumeric bytes/avg_s")
    # Bandwidth from unrounded latency: the CSV's 3-decimal busbw column rounds
    # every small message to zero.
    df["bw"] = df["bytes"] / df["avg_s"] / 1e9 * 2 * (ALLREDUCE_NODE_COUNT - 1) / ALLREDUCE_NODE_COUNT
    return df


def fig_interconnect(
    df: pd.DataFrame,
    out: str,
    fmts: list[str],
    *,
    title: str | None = None,
    footnote: str | None = None,
) -> None:
    agg = (df.groupby(["collective", "transport", "bytes"], as_index=False)
             .agg(avg_s=("avg_s", "mean"), bw=("bw", "mean"),
                  bw_lo=("bw", "min"), bw_hi=("bw", "max"), runs=("bw", "size")))
    transports = sorted(agg["transport"].unique(), key=lambda t: (t != "roce", t))
    collectives = [c for c in COLLECTIVE_STYLE if c in set(agg["collective"])]

    content_height = INTERCONNECT_FIGURE_WIDTH_INCHES / INTERCONNECT_FIGURE_ASPECT_RATIO
    footnote_height = FOOTNOTE_HEIGHT_INCHES if footnote else 0.0
    figure_height = content_height + footnote_height + (TITLE_HEIGHT_INCHES if title else 0.0)
    figure_size: tuple[float, float] = (INTERCONNECT_FIGURE_WIDTH_INCHES, figure_height)
    fig, ax = plt.subplots(figsize=figure_size, constrained_layout=False)
    for transport in transports:
        color = _style(transport)["color"]
        for coll in collectives:
            sub = agg[(agg["transport"] == transport)
                      & (agg["collective"] == coll)].sort_values("bytes")
            if sub.empty:
                continue
            line = dict(color=color, linestyle=COLLECTIVE_STYLE[coll]["linestyle"],
                        marker=COLLECTIVE_STYLE[coll]["marker"], markersize=2.6,
                        linewidth=1.1)
            ax.plot(sub["bytes"], sub["bw"], **line)
            ax.fill_between(sub["bytes"], sub["bw_lo"], sub["bw_hi"],
                            color=color, alpha=0.15, linewidth=0)
    ax.set_yscale("log")
    # Keep the line-rate reference in view even when every transport is far
    # below it (TCP plateaus near 2-3 GB/s).
    ax.set_ylim(min(1e-3, float(agg["bw_lo"].min()) / 2),
                max(float(agg["bw_hi"].max()), LINE_RATE_GBPS) * 2)
    ax.set_ylabel("Bus bandwidth (GB/s)", fontsize=8)
    ax.set_xlabel("Message size", fontsize=8)
    ax.axhline(LINE_RATE_GBPS, color="0.35", linestyle=":", linewidth=0.9)
    ax.annotate(f"200 Gb/s line rate ({LINE_RATE_GBPS:.0f} GB/s)",
                xy=(float(agg["bytes"].min()) * 2, LINE_RATE_GBPS),
                xytext=(0, -8), textcoords="offset points",
                fontsize=6.0, color="0.25", va="top")
    ax.set_xscale("log", base=2)
    ticks = [2 ** k for k in (3, 7, 11, 15, 19, 23, 27, 30)]
    ax.set_xticks([t for t in ticks if agg["bytes"].min() <= t <= agg["bytes"].max()])
    ax.xaxis.set_major_formatter(FuncFormatter(_bytes_fmt))
    ax.xaxis.set_minor_formatter(NullFormatter())
    ax.tick_params(labelsize=6.5)
    plt.setp(ax.get_xticklabels(), rotation=30, ha="right")
    fig.subplots_adjust(
        left=0.2, right=0.98,
        bottom=(content_height * 0.42 + footnote_height) / figure_height,
        top=(content_height * 0.76 + footnote_height) / figure_height,
    )
    handles = [Line2D([], [], color=_style(t)["color"], label=_style(t)["label"])
               for t in transports]
    handles += [Line2D([], [], color="0.35", linestyle=COLLECTIVE_STYLE[c]["linestyle"],
                       marker=COLLECTIVE_STYLE[c]["marker"], markersize=3,
                       label=COLLECTIVE_STYLE[c]["label"]) for c in collectives]
    fig.legend(
        handles=handles,
        fontsize=5.8,
        ncol=4,
        frameon=False,
        loc="upper center",
        bbox_to_anchor=(0.5, (content_height * 0.98 + footnote_height) / figure_height),
    )
    if title:
        fig.text(0.5, 1.0 - TITLE_HEIGHT_INCHES / figure_height / 2,
                 title, fontsize=TITLE_FONT_SIZE, ha="center", va="center")
    if footnote:
        fig.text(0.2, FOOTNOTE_HEIGHT_INCHES / figure_height / 2,
                 footnote, fontsize=FOOTNOTE_FONT_SIZE, ha="left", va="center")
    save(fig, "allreduce_four_nodes", out, fmts)

    # Plateau and floor per transport/primitive, for the text.
    rows: list[str] = []
    for (coll, transport), g in agg.groupby(["collective", "transport"]):
        g = g.sort_values("bytes")
        rows.append(f"| {coll} | {_style(transport)['label']} | {int(g['runs'].max())} | "
                    f"{g.iloc[0]['avg_s'] * 1e6:.1f} | {g.iloc[-1]['bw']:.2f} |")
    table = ["| primitive | transport | runs | latency @ smallest (µs) | bandwidth @ largest (GB/s) |",
             "|---|---|--:|--:|--:|"] + rows
    if title:
        table = [title, "", *table]
    if footnote:
        table.extend(["", footnote])
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "allreduce_four_nodes_table.md"), "w") as handle:
        handle.write("\n".join(table) + "\n")
    print(f"  wrote {os.path.join(out, 'allreduce_four_nodes_table.md')}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("dirs", nargs="+", help="result directories holding four-rank allreduce_ray_*.csv")
    ap.add_argument(
        "--out", help="output directory (default: first campaign/figs/stats)"
    )
    ap.add_argument("--format", default="both", choices=["pdf", "png", "both"])
    ap.add_argument("--serif", action="store_true")
    ap.add_argument("--title", help="node-group caption above the legend")
    ap.add_argument("--footnote", help="hardware annotation below the plot")
    args = ap.parse_args()
    campaign_roots = [campaign_root_from_input(directory) for directory in args.dirs]
    args.dirs = [str(resolve_campaign_results_dir(directory))
                 for directory in campaign_roots]
    args.out = str(resolve_campaign_output_path(
        args.out, args.dirs[0], default_subdir="figs/stats"
    ))
    set_rc(200, args.serif)
    df = load(args.dirs)
    if df.empty:
        print("no allreduce_ray_*.csv found; run scripts/ray_allreduce_bench.sh")
        return 0
    figure_formats = ["png", "pdf"] if args.format == "both" else [args.format]
    fig_interconnect(df, args.out, figure_formats, title=args.title, footnote=args.footnote)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
