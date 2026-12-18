#!/usr/bin/env python3
"""Admission checks for the Grace unified memory pool on each serving node."""
from __future__ import annotations

import math
import os
from pathlib import Path
import stat
import sys
from typing import NamedTuple, TypedDict

GIBIBYTE = 1 << 30
RECLAIM_RETRY_MARGIN = 2 * GIBIBYTE
DEFAULT_RAY_MEMORY_THRESHOLD = 0.95
PROBE_TIMEOUT_SECONDS = 60
RECLAIM_TIMEOUT_SECONDS = 600


class RayNode(TypedDict):
    Alive: bool
    NodeManagerAddress: str
    Resources: dict[str, float]


class MemoryReading(NamedTuple):
    free: int
    available: int
    total: int
    target: int
    reserve: int
    usable: int


def meminfo() -> tuple[int, int, int]:
    fields: dict[str, int] = {}
    with open('/proc/meminfo') as handle:
        for line in handle:
            key, _, value = line.partition(':')
            if key in {'MemFree', 'MemAvailable', 'MemTotal'}:
                number, unit = value.split()
                if unit != 'kB':
                    raise ValueError(f'unexpected memory unit for {key}: {unit}')
                fields[key] = int(number) * 1024
    free, available, total = (fields[key] for key in ('MemFree', 'MemAvailable', 'MemTotal'))
    if total <= 0 or not 0 <= free <= total or not 0 <= available <= total:
        raise ValueError('invalid /proc/meminfo memory counters')
    return free, available, total


def reclaim_cache(cache: str) -> None:
    # DONTNEED is advisory and does not evict dirty or mapped pages reliably.
    for root, _, files in os.walk(cache, followlinks=False):
        for name in files:
            try:
                descriptor = os.open(os.path.join(root, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    if stat.S_ISREG(os.fstat(descriptor).st_mode):
                        os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
                finally:
                    os.close(descriptor)
            except OSError:
                continue


def container_memory() -> tuple[int, int] | None:
    """Return the tightest cgroup v2 limit and reclaimable headroom."""
    root = Path("/sys/fs/cgroup")
    membership = Path("/proc/self/cgroup").read_text().splitlines()
    relative = next((line.removeprefix("0::/") for line in membership if line.startswith("0::/")), None)
    if relative is None:
        return None
    group = (root / relative).resolve()
    if not group.is_relative_to(root):
        raise ValueError("invalid cgroup v2 membership path")
    limits: list[tuple[int, int]] = []
    for directory in (group, *group.parents):
        if not directory.is_relative_to(root):
            break
        limit_path = directory / "memory.max"
        if not limit_path.is_file():
            continue
        limit_text = limit_path.read_text().strip()
        if limit_text == "max":
            continue
        limit = int(limit_text)
        current = int((directory / "memory.current").read_text())
        counters = dict(line.split() for line in (directory / "memory.stat").read_text().splitlines())
        inactive = int(counters["inactive_file"])
        if min(limit, current, inactive) < 0:
            raise ValueError("invalid cgroup v2 memory counters")
        limits.append((limit, max(0, limit - current + min(current, inactive))))
    if not limits:
        return None
    return min(limit for limit, _ in limits), min(available for _, available in limits)


def memory_budget(utilization: float, distributed: bool) -> MemoryReading:
    free, available, total = meminfo()
    need = math.ceil(utilization * total)
    reserve = 0
    usable = available
    if distributed:
        threshold = float(os.environ.get('RAY_memory_usage_threshold', str(DEFAULT_RAY_MEMORY_THRESHOLD)))
        if not math.isfinite(threshold) or not 0 < threshold <= 1:
            raise ValueError('invalid Ray memory usage threshold')
        # Ray can kill workers before the host exhausts unified memory.
        limit = total
        if container := container_memory():
            limit = min(total, container[0])
            usable = min(available, container[1])
        reserve = limit - math.floor(threshold * limit)
    return MemoryReading(free, available, total, need, reserve, usable)


def should_reclaim(reading: MemoryReading) -> bool:
    required = reading.target + reading.reserve
    return min(reading.free, reading.usable) < required and reading.usable >= required - RECLAIM_RETRY_MARGIN


def report(node: str, reading: MemoryReading) -> bool:
    passed = reading.usable >= reading.target + reading.reserve
    container = f', cgroup headroom {reading.usable / GIBIBYTE:.1f} GiB' if reading.usable < reading.available else ''
    print(f'[launch]   {node}: available {reading.available / GIBIBYTE:.1f} of {reading.total / GIBIBYTE:.1f} GiB '
          f'(free {reading.free / GIBIBYTE:.1f} GiB), need {reading.target / GIBIBYTE:.1f} GiB '
          f'+ {reading.reserve / GIBIBYTE:.1f} GiB Ray reserve{container}: {"ok" if passed else "LOW"}', flush=True)
    return passed


def verify_membership(nodes: list[RayNode], expected: set[str]) -> None:
    gpu_nodes = [node for node in nodes if node.get('Alive') and node['Resources'].get('GPU', 0) > 0]
    if len(gpu_nodes) != len(expected) or {node['NodeManagerAddress'] for node in gpu_nodes} != expected \
            or any(node['Resources']['GPU'] != 1 for node in gpu_nodes):
        raise ValueError('Ray GPU membership changed during memory preflight')


def main() -> int:
    utilization = float(os.environ['GPU_UTIL'])
    if not math.isfinite(utilization) or not 0 < utilization <= 1:
        raise ValueError('GPU_UTIL must satisfy 0 < value <= 1')
    if sys.argv[1] == 'local':
        reading = memory_budget(utilization, False)
        if should_reclaim(reading):
            print('[launch]   local: attempting clean HF file-page reclamation', flush=True)
            reclaim_cache(os.environ['HF_HUB_CACHE'])
            reading = memory_budget(utilization, False)
        low = [] if report('local', reading) else ['local']
    else:
        import ray

        expected = set(os.environ['EXPECTED_RAY_IPS'].split())
        if not expected:
            raise ValueError('no expected Ray GPU nodes')
        nodes = sorted(expected)
        ray.init(address='auto', log_to_driver=False)
        try:
            verify_membership(ray.nodes(), expected)
            pins = {ip: {'resources': {f'node:{ip}': 0.001}, 'num_cpus': 0} for ip in nodes}
            probes = {ip: ray.remote(**pins[ip])(memory_budget) for ip in nodes}
            readings = ray.get([probes[ip].remote(utilization, True) for ip in nodes], timeout=PROBE_TIMEOUT_SECONDS)
            candidates = [ip for ip, reading in zip(nodes, readings, strict=True) if should_reclaim(reading)]
            if candidates:
                for ip in candidates:
                    print(f'[launch]   node {ip}: attempting clean HF file-page reclamation', flush=True)
                ray.get([ray.remote(**pins[ip])(reclaim_cache).remote(os.environ['HF_HUB_CACHE'])
                         for ip in candidates], timeout=RECLAIM_TIMEOUT_SECONDS)
                # Recheck all nodes after reclamation, including nodes whose initial reading passed.
                readings = ray.get([probes[ip].remote(utilization, True) for ip in nodes], timeout=PROBE_TIMEOUT_SECONDS)
            verify_membership(ray.nodes(), expected)
            low = [ip for ip, reading in zip(nodes, readings, strict=True) if not report(f'node {ip}', reading)]
        finally:
            ray.shutdown()
    if low:
        print('[launch] MEMORY PREFLIGHT FAILED: usable memory is below the target and reserve on '
              + ', '.join(low), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (KeyError, OSError, ValueError) as error:
        sys.exit(f'[launch] memory preflight error: {error}')
