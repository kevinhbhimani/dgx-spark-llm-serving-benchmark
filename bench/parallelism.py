"""Parallelism sizes encoded by benchmark configuration labels."""
from __future__ import annotations

import re
import sys

PARALLEL_SIZE_PATTERN = r"(?:[2-9][0-9]*|1[0-9]+)"
PARALLEL_CONFIG_PATTERN = (
    rf"(?:single|tp{PARALLEL_SIZE_PATTERN}(?:pp{PARALLEL_SIZE_PATTERN})?"
    rf"|pp{PARALLEL_SIZE_PATTERN})"
)
PARALLEL_SIZES_PATTERN = re.compile(
    rf"(?:tp(?P<tensor>{PARALLEL_SIZE_PATTERN}))?"
    rf"(?:pp(?P<pipeline>{PARALLEL_SIZE_PATTERN}))?"
)


def parallel_sizes(label: str) -> tuple[int, int]:
    """Return (TP, PP) for a canonical configuration label."""
    if label == "single":
        return 1, 1
    match = PARALLEL_SIZES_PATTERN.fullmatch(label)
    if match and label:
        return int(match[1] or 1), int(match[2] or 1)
    raise ValueError(f"invalid parallelism {label!r}; use single, tpN, ppN, or tpNppM (N and M >= 2)")


def parallel_node_count(label: str, *, default: int | None = None) -> int:
    """Return the GPU count for a configuration on one-GPU nodes."""
    try:
        tensor_size, pipeline_size = parallel_sizes(label)
    except ValueError:
        if default is None:
            raise
        return default
    return tensor_size * pipeline_size


def parallel_config_order(label: str) -> tuple[int, int, int]:
    """Keep single first, followed by TP, PP, and combined configurations."""
    tensor_size, pipeline_size = parallel_sizes(label)
    family = (1 if tensor_size > 1 else 0) + (2 if pipeline_size > 1 else 0)
    return family, tensor_size, pipeline_size


if __name__ == "__main__":
    try:
        sizes = parallel_sizes(sys.argv[1])
        print(*sizes, sizes[0] * sizes[1])
    except (IndexError, ValueError) as error:
        raise SystemExit(str(error)) from error
