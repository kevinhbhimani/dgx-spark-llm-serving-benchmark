"""Parse byte counts with optional binary size units."""

from __future__ import annotations

import re
import sys

BYTES_PER_UNIT: dict[str, int] = {"GiB": 2**30, "MiB": 2**20, "KiB": 2**10, "B": 1}
MESSAGE_SIZE_PATTERN = re.compile(r"([0-9]+)\s*(GiB|MiB|KiB|B)?")
FLOAT32_BYTES = 4
MAX_PAYLOAD_BYTES = (1 << 63) - 1


def parse_message_size(value: str) -> int:
    match = MESSAGE_SIZE_PATTERN.fullmatch(value.strip())
    if match is None:
        raise ValueError("expected a positive integer byte count or a B, KiB, MiB, or GiB size")
    amount = int(match[1])
    if amount == 0:
        raise ValueError("message size must be positive")
    return amount * BYTES_PER_UNIT[match[2] or "B"]


if __name__ == "__main__":
    try:
        sizes = [parse_message_size(value) for value in sys.argv[1:]]
        if not sizes or any(size % FLOAT32_BYTES or size > MAX_PAYLOAD_BYTES for size in sizes):
            raise ValueError("payload sizes must be positive multiples of 4 bytes and fit in a signed 64-bit integer")
        if len(sizes) != len(set(sizes)):
            raise ValueError("payload sizes must be unique")
    except ValueError as error:
        sys.exit(f"[microbench] {error}")
    print(*sizes)
