#!/usr/bin/env python3
"""Separate structured cluster setup differences from runtime diagnostics."""
from __future__ import annotations

import datetime
from itertools import count
import json
from pathlib import Path
import sys
from typing import TypeAlias


SETUP_DIFFERENCE_PREFIX = "[cluster-setup-difference] "
EXPECTED_ARGUMENT_COUNT = 3
LOG_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%S.%fZ"
JsonValue: TypeAlias = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]


def record_differences(log_base_path: Path, diagnostics: str, campaign_out_dir: str) -> None:
    records: list[JsonObject] = []
    captured_at = datetime.datetime.now(datetime.timezone.utc)
    captured_at_utc = captured_at.isoformat()
    for line in diagnostics.splitlines():
        if not line.startswith(SETUP_DIFFERENCE_PREFIX):
            print(line, file=sys.stderr)
            continue
        record: JsonObject = json.loads(line[len(SETUP_DIFFERENCE_PREFIX):])
        if not isinstance(record, dict) or record.get("severity") not in ("warning", "error") \
                or not isinstance(record.get("field"), str) \
                or not isinstance(record.get("message"), str) \
                or not isinstance(record.get("values_by_node"), dict):
            raise ValueError("invalid cluster setup difference record")
        record["captured_at_utc"] = captured_at_utc
        record["campaign_out_dir"] = campaign_out_dir or None
        records.append(record)
    if not records:
        return
    log_base_path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = captured_at.strftime(LOG_TIMESTAMP_FORMAT)
    for collision_index in count():
        collision_suffix = f"_{collision_index}" if collision_index else ""
        log_path = log_base_path.with_name(
            f"{log_base_path.stem}_{timestamp}{collision_suffix}{log_base_path.suffix}"
        )
        try:
            handle = log_path.open("x", encoding="utf-8")
        except FileExistsError:
            continue
        try:
            with handle:
                for record in records:
                    handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
        except OSError:
            log_path.unlink(missing_ok=True)
            raise
        break
    fields = ", ".join(sorted({str(record["field"]) for record in records}))
    severity = "ERROR" if any(record["severity"] == "error" for record in records) else "WARNING"
    print(f"[cluster-setup] {severity}: differences in {fields}; details: {log_path}", file=sys.stderr)


def main() -> int:
    if len(sys.argv) != EXPECTED_ARGUMENT_COUNT:
        raise ValueError("usage: cluster_setup_differences.py LOG_BASE_PATH CAMPAIGN_OUT_DIR")
    record_differences(Path(sys.argv[1]), sys.stdin.read(), sys.argv[2])
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        raise SystemExit(f"[cluster-setup] cannot record setup differences: {error}") from error
