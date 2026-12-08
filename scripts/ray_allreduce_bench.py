#!/usr/bin/env python3
"""Cluster-wide NCCL all-reduce microbenchmark over the shared Ray cluster.

It needs no SSH or MPI between the nodes. This script runs inside
the serving container on the head node (see scripts/ray_allreduce_bench.sh),
pins one actor per Ray node, and times torch.distributed all-reduce across the
ConnectX link for sizes from 1 MiB to 32 GiB. The numbers feed the paper's
communication model for TP2 (per-layer all-reduce latency) and PP2 (per-stage
activation transfer bandwidth).

Run it while NO model is being served. Each task reserves its node's GPU through
Ray, and the shell wrapper also rejects a live vLLM process.

Prints one CSV row per size:  bytes,avg_s,min_s,algbw_GBps,busbw_GBps
(busbw equals algbw for all-reduce at world size 2: 2(n-1)/n = 1).

Usage (inside the container):
    python3 ray_allreduce_bench.py "RANK0_IP RANK1_IP ..." [PORT [MIN_BW ["BYTES ..."]]]
"""
from __future__ import annotations
import math
import os
import subprocess
import sys
import time

import ray
from ray.exceptions import GetTimeoutError

SIZES: list[int] = [1 << exponent for exponent in (20, 25, 28, 30, 32, 33, 34, 35)]
GATE_PAYLOAD_BYTES = 1 << 30
FLOAT32_BYTES = 4
RANK_SWEEP_TIMEOUT_SECONDS: int = 3600


def _transport_label(debug_path: str) -> str:
    """Require channel evidence: merely opening an IB plugin proves nothing."""
    try:
        with open(debug_path, encoding="utf-8", errors="replace") as handle:
            nccl_log = handle.read()
    except OSError:
        return "unknown"
    ib = "via NET/IB" in nccl_log
    socket = "via NET/Socket" in nccl_log
    return "mixed" if ib and socket else "IB" if ib else "Socket" if socket else "unknown"


def _validated_results(
    all_results: list[tuple[str, list[tuple[int, float, float]]]],
    sizes: list[int],
    expected_transport: str,
    node_count: int = 2,
) -> list[tuple[int, float, float]]:
    """Reject incomplete/invalid ranks and retain the slower rank per size."""
    if len(all_results) != node_count:
        raise ValueError(f"expected exactly {node_count} rank results")
    labels = [label for label, _ in all_results]
    if any(label != expected_transport for label in labels):
        raise ValueError(
            f"expected {expected_transport} channels on every rank, got {labels}")
    for _, rank_results in all_results:
        if [row[0] for row in rank_results] != sizes:
            raise ValueError("a rank returned an incomplete size sweep")
        for _, avg, minimum in rank_results:
            if not (math.isfinite(avg) and math.isfinite(minimum)
                    and 0 < minimum <= avg):
                raise ValueError("a rank returned invalid timings")
    return [
        (size, max(rank[1][index][1] for rank in all_results),
         max(rank[1][index][2] for rank in all_results))
        for index, size in enumerate(sizes)
    ]


def _gpu_processes() -> list[str]:
    """Return local compute processes without creating a CUDA context."""
    completed = subprocess.run(
        [
            "nvidia-smi",
            "--query-compute-apps=pid,process_name,used_gpu_memory",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"nvidia-smi failed: {completed.stderr.strip()}")
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def _worker(
    rank: int,
    world: int,
    head_ip: str,
    expected_ip: str,
    port: int,
    sizes: list[int],
    iters: int,
    warmup: int,
) -> tuple[str, list[tuple[int, float, float]], str]:
    import datetime
    import tempfile
    from contextlib import ExitStack

    import ray as node_ray

    node_ip = node_ray.util.get_node_ip_address()
    if node_ip != expected_ip:
        raise RuntimeError(f"rank {rank} ran on {node_ip}, expected {expected_ip}")
    with ExitStack() as cleanup:
        log_directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="nccl-"))
        debug_path = os.path.join(log_directory, "transport.log")
        os.environ.update(
            NCCL_DEBUG="INFO", NCCL_DEBUG_SUBSYS="INIT,NET", NCCL_DEBUG_FILE=debug_path,
        )
        import torch
        import torch.distributed as dist

        dist.init_process_group(
            "nccl",
            init_method=f"tcp://{head_ip}:{port}",
            rank=rank,
            world_size=world,
            timeout=datetime.timedelta(minutes=10),
        )
        cleanup.callback(dist.destroy_process_group)
        dev = torch.device("cuda:0")
        results = []
        for size in sizes:
            n = size // FLOAT32_BYTES
            buf = torch.ones(n, dtype=torch.float32, device=dev)
            for _ in range(warmup):
                dist.all_reduce(buf)
            torch.cuda.synchronize(dev)
            dist.barrier()
            times = []
            for _ in range(iters):
                torch.cuda.synchronize(dev)
                t0 = time.perf_counter()
                dist.all_reduce(buf)
                torch.cuda.synchronize(dev)
                times.append(time.perf_counter() - t0)
            avg = sum(times) / len(times)
            results.append((size, avg, min(times)))
            del buf
        transport = _transport_label(debug_path)
        # The wrapper saves stderr beside the CSV, preserving the channel and
        # device evidence that justified this gate for later paper auditing.
        try:
            with open(debug_path, encoding="utf-8", errors="replace") as handle:
                evidence = "".join(line for line in handle if "NET/" in line)
        except OSError:
            evidence = ""
        return transport, results, evidence


def main() -> int:
    if os.environ.get("SINGLE_NODE_ONLY") == "1":
        sys.stderr.write(
            "[microbench] all-reduce benchmarking requires at least two nodes\n"
        )
        return 2
    arguments = sys.argv[1:]
    requires_full_cluster = arguments[:1] == ["--require-full-cluster"]
    if requires_full_cluster:
        arguments = arguments[1:]
    if not 1 <= len(arguments) <= 4:
        sys.stderr.write(
            "usage: ray_allreduce_bench.py [--require-full-cluster] 'RANK0_IP RANK1_IP ...' "
            '[PORT [MIN_BW ["BYTES ..."]]]\n'
        )
        return 2
    node_ips = arguments[0].split()
    if len(node_ips) < 2 or len(set(node_ips)) != len(node_ips):
        sys.stderr.write("[microbench] at least two distinct Ray GPU nodes are required\n")
        return 2
    head_ip = node_ips[0]
    try:
        port = int(arguments[1]) if len(arguments) > 1 else 29517
        min_bw = float(arguments[2]) if len(arguments) > 2 else 16.0
        sizes = [int(size) for size in arguments[3].split()] if len(arguments) > 3 else SIZES
    except ValueError as exc:
        sys.stderr.write(f"[microbench] invalid numeric argument: {exc}\n")
        return 2
    if not 1 <= port <= 65535:
        sys.stderr.write("[microbench] PORT must be in [1, 65535]\n")
        return 2
    if not math.isfinite(min_bw) or min_bw <= 0:
        sys.stderr.write("[microbench] thresholds must be finite and positive\n")
        return 2
    if (not sizes or len(sizes) != len(set(sizes))
            or any(not 0 < size < 1 << 63 or size % FLOAT32_BYTES for size in sizes)):
        sys.stderr.write("[microbench] sizes must be unique positive multiples of 4 bytes within int64\n")
        return 2

    iters, warmup = 20, 5

    ray.init(address="auto", log_to_driver=True)
    alive = sorted(
        node["NodeManagerAddress"] for node in ray.nodes()
        if node.get("Alive") and node.get("Resources", {}).get("GPU", 0) > 0
    )
    if requires_full_cluster and sorted(node_ips) != alive:
        sys.stderr.write(f"[microbench] expected exactly Ray GPU nodes {sorted(node_ips)}, got {alive}\n")
        return 1
    missing_nodes = sorted(set(node_ips).difference(alive))
    if missing_nodes:
        sys.stderr.write(
            f"[microbench] selected Ray GPU nodes unavailable: {missing_nodes}; live GPU nodes: {alive}\n"
        )
        return 1
    sys.stderr.write(f"[microbench] all-reduce nodes in rank order: {' '.join(node_ips)}\n")

    probes = []
    for ip in node_ips:
        probe = ray.remote(
            num_cpus=0, resources={f"node:{ip}": 0.001}
        )(_gpu_processes)
        probes.append(probe.remote())
    try:
        processes = ray.get(probes, timeout=60)
    except GetTimeoutError:
        for ref in probes:
            ray.cancel(ref, force=True)
        sys.stderr.write("[microbench] timed out checking all GPUs for idleness\n")
        return 1
    busy = [
        f"{ip}: {', '.join(lines)}"
        for ip, lines in zip(node_ips, processes)
        if lines
    ]
    if busy:
        sys.stderr.write(
            "[microbench] all GPUs must be idle; compute processes found: "
            + "; ".join(busy) + "\n"
        )
        return 1

    remotes = []
    for rank, ip in enumerate(node_ips):
        fn = ray.remote(
            num_cpus=0, num_gpus=1, max_calls=1, resources={f"node:{ip}": 0.001}
        )(_worker)
        remotes.append(
            fn.remote(
                rank, len(node_ips), head_ip, ip, port, sizes, iters, warmup
            )
        )
    try:
        all_results = ray.get(remotes, timeout=RANK_SWEEP_TIMEOUT_SECONDS)
    except (Exception, KeyboardInterrupt) as error:
        for ref in remotes:
            ray.cancel(ref, force=True)
        if isinstance(error, GetTimeoutError):
            sys.stderr.write(
                f"[microbench] all-reduce tasks timed out after {RANK_SWEEP_TIMEOUT_SECONDS}s\n"
            )
            return 1
        raise
    expected_transport = "Socket" if os.environ.get("NCCL_IB_DISABLE", "0") == "1" else "IB"
    for rank, (label, _, evidence) in enumerate(all_results):
        sys.stderr.write(f"[microbench] rank {rank} observed NET/{label}\n{evidence}")
    try:
        results = _validated_results(
            [(label, rows) for label, rows, _ in all_results], sizes,
            expected_transport, len(node_ips),
        )
    except ValueError as exc:
        sys.stderr.write(f"[microbench] {exc}\n")
        return 1

    print("bytes,avg_s,min_s,algbw_GBps,busbw_GBps")
    bandwidths: dict[int, float] = {}
    for size, avg, mn in results:
        bw = size / avg / 1e9
        bus_bandwidth = bw * 2 * (len(node_ips) - 1) / len(node_ips)
        bandwidths[size] = bus_bandwidth
        print(f"{size},{avg:.6e},{mn:.6e},{bw:.3f},{bus_bandwidth:.3f}")

    largest_size = max(sizes)
    largest_label = (f"{largest_size // GATE_PAYLOAD_BYTES}GiB"
                     if largest_size % GATE_PAYLOAD_BYTES == 0 else f"{largest_size} B")
    if largest_size != GATE_PAYLOAD_BYTES:
        sys.stderr.write(f"[microbench] {largest_label} bus bandwidth {bandwidths[largest_size]:.3f} GB/s\n")
    if GATE_PAYLOAD_BYTES not in bandwidths:
        sys.stderr.write("[microbench] 1GiB acceptance check skipped for the requested payloads\n")
        return 0
    bandwidth = bandwidths[GATE_PAYLOAD_BYTES]
    sys.stderr.write(f"[microbench] 1GiB bus bandwidth {bandwidth:.3f} GB/s "
                     f"(minimum {min_bw:.3f} GB/s)\n")
    if not math.isfinite(bandwidth) or bandwidth < min_bw:
        sys.stderr.write(
            "[microbench] interconnect acceptance thresholds were not met\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
