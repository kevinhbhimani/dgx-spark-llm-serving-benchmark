"""Message-size selection and axis labels for interconnect figures."""

from __future__ import annotations

import argparse
import re
from collections.abc import Iterable, Sequence

import pandas as pd
from matplotlib.axes import Axes
from matplotlib.ticker import NullFormatter

BYTES_PER_UNIT: dict[str, int] = {"GiB": 2**30, "MiB": 2**20, "KiB": 2**10, "B": 1}
MESSAGE_SIZE_PATTERN = re.compile(r"([0-9]+)\s*(GiB|MiB|KiB|B)?")
MAXIMUM_TICK_COUNT = 8


def parse_message_size(value: str) -> int:
    match = MESSAGE_SIZE_PATTERN.fullmatch(value.strip())
    if match is None:
        raise argparse.ArgumentTypeError("expected a positive integer byte count or a B, KiB, MiB, or GiB size")
    amount = int(match[1])
    if amount == 0:
        raise argparse.ArgumentTypeError("message size must be positive")
    return amount * BYTES_PER_UNIT[match[2] or "B"]


def add_message_sizes_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sizes", nargs="+", type=parse_message_size, metavar="SIZE",
        help="plot only these measured sizes in bytes or with B, KiB, MiB, or GiB units "
             "(default: all measured sizes)",
    )


def select_message_sizes(
    measurements: pd.DataFrame, requested_sizes: Sequence[int] | None
) -> pd.DataFrame:
    if requested_sizes is None:
        return measurements
    if measurements.empty:
        raise ValueError("no measured message sizes in the input")
    missing_sizes = set(requested_sizes).difference(measurements["bytes"])
    if missing_sizes:
        missing = ", ".join(str(size) for size in sorted(missing_sizes))
        raise ValueError(f"requested sizes absent from input (bytes): {missing}")
    return measurements.loc[measurements["bytes"].isin(requested_sizes)]


def format_message_size(size: int) -> str:
    for unit, unit_bytes in BYTES_PER_UNIT.items():
        if size >= unit_bytes:
            return f"{size / unit_bytes:g} {unit}"
    raise ValueError("message size must be positive")


def set_message_size_axis(axis: Axes, message_sizes: Iterable[int]) -> None:
    ticks = sorted(set(message_sizes))
    if len(ticks) > MAXIMUM_TICK_COUNT:
        last_index = len(ticks) - 1
        ticks = [
            ticks[round(index * last_index / (MAXIMUM_TICK_COUNT - 1))]
            for index in range(MAXIMUM_TICK_COUNT)
        ]
    axis.set_xscale("log", base=2)
    axis.set_xticks(ticks, labels=[format_message_size(size) for size in ticks], rotation=30, ha="right")
    axis.xaxis.set_minor_formatter(NullFormatter())
