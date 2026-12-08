#!/usr/bin/env python3
"""Two-node interconnect microbench: all-reduce AND point-to-point over Ray.

This is the supplement to scripts/ray_allreduce_bench.py that the PMBS paper's
"why TP loses" section needs but the sealed campaign did not collect:

  * all-reduce (the TP=2 collective: two per layer per decode step), and
  * send/recv ping-pong (the PP=2 primitive: one activation hand-off per stage
    boundary) -- so the paper can *measure* the PP interconnect cost instead of
    asserting it, and contrast it with the TP all-reduce cost on the same link.

It also records the transport NCCL actually used. The launch environment
(NCCL_IB_DISABLE plus the socket-thread knobs) only says which transport was
*requested*: NCCL_IB_DISABLE=0 permits RDMA but NCCL still falls back to
sockets when the RoCE handshake fails, so a run can post TCP numbers under a
"roce" label. To label rows by what actually carried the data, each worker
enables NCCL_DEBUG=INFO for its own process and reads the per-channel
"via NET/IB" / "via NET/Socket" lines from NCCL_DEBUG_FILE. Transport is fixed
when the Ray workers are launched (scripts/start_ray.sh reads NCCL_IB_DISABLE),
so this script does NOT override it -- it measures whatever the running cluster
uses and labels the rows accordingly. To compare transports, restart Ray on
both nodes under each setting and run this once per setting:

    # TCP sockets (the sealed-campaign default)
    NCCL_IB_DISABLE=1 scripts/start_ray.sh head  # repeat on the worker
    scripts/interconnect_extra_bench.sh

    # RoCE / RDMA
    NCCL_IB_DISABLE=0 scripts/start_ray.sh head    # repeat on the worker
    scripts/interconnect_extra_bench.sh

    # multi-stream sockets (no RDMA, cheap tuning)
    NCCL_IB_DISABLE=1 NCCL_NSOCKS_PERTHREAD=4 NCCL_SOCKET_NTHREADS=4 scripts/start_ray.sh head
    scripts/interconnect_extra_bench.sh

Like the all-reduce bench it runs with NO model being served (each task
reserves its node's GPU through Ray and the wrapper rejects a live vLLM).

Prints CSV rows:  collective,transport,bytes,avg_s,min_s,algbw_GBps,busbw_GBps
For world size 2 all-reduce busbw == algbw (2(n-1)/n = 1); for the send/recv
ping-pong avg_s/min_s are one-way (round-trip halved) and busbw is the
one-way size/time.

Usage (inside the container):
    python3 ray_interconnect_bench.py HEAD_IP WORKER_IP [PORT ["BYTES ..."]]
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
FLOAT32_BYTES = 4
GIBIBYTE_BYTES = 1 << 30
RANK_SWEEP_TIMEOUT_SECONDS: int = 3600
ITERS, WARMUP = 20, 5

# NCCL INFO log markers naming the transport each channel used. The
# per-channel lines are authoritative; plugin-selection lines can appear even
# when the data path falls back to sockets and do not verify data transport.
_NCCL_IB_CHANNEL_MARKER = "via NET/IB"
_NCCL_SOCKET_CHANNEL_MARKER = "via NET/Socket"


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


def _socket_tuning_suffix() -> str:
    """Return "-tuned-xN" when socket threading is raised above the default."""
    import os

    nsocks = int(os.environ.get("NCCL_NSOCKS_PERTHREAD", "1") or "1")
    nthreads = int(os.environ.get("NCCL_SOCKET_NTHREADS", "1") or "1")
    return f"-tuned-x{nsocks * nthreads}" if nsocks * nthreads > 1 else ""


def _env_transport_label() -> str:
    """Name the transport the launch environment *requested* (fallback only).

    scripts/start_ray.sh bakes NCCL_IB_DISABLE and the socket-thread knobs into
    the worker container. These say which transport was asked for, not which
    one NCCL settled on, so this is used only when the NCCL log is unavailable.
    """
    import os

    if os.environ.get("NCCL_IB_DISABLE", "0") == "0":
        return "roce"
    return f"tcp{_socket_tuning_suffix()}"


def _transport_label(debug_path: str) -> str:
    """Name the transport NCCL actually selected, from its INFO log.

    NCCL_IB_DISABLE=0 only permits RDMA; NCCL still falls back to sockets when
    the RoCE handshake fails, so a run can post TCP numbers while the launch
    environment says RoCE. The per-channel lines record the transport each
    channel really used, so they are the authority. Plugin-selection lines
    cannot verify the transport. When the log is missing or inconclusive, use the
    launch environment and flag the label with a trailing "?" so the row is not
    read as a verified transport.
    """
    try:
        with open(debug_path, encoding="utf-8", errors="replace") as handle:
            nccl_log = handle.read()
    except OSError:
        nccl_log = ""
    ib = _NCCL_IB_CHANNEL_MARKER in nccl_log
    socket = _NCCL_SOCKET_CHANNEL_MARKER in nccl_log
    if ib and socket:
        return "mixed"
    if ib:
        transport = "roce"
    elif socket:
        transport = "tcp"
    else:
        return f"{_env_transport_label()}?"
    if transport == "tcp":
        return f"tcp{_socket_tuning_suffix()}"
    return transport


def _worker(
    rank: int,
    world: int,
    head_ip: str,
    expected_ip: str,
    port: int,
    collective: str,
    sizes: list[int] | None = None,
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
        for size in SIZES if sizes is None else sizes:
            n = size // FLOAT32_BYTES
            buf = torch.ones(n, dtype=torch.float32, device=dev)
            if collective == "allreduce":
                for _ in range(WARMUP):
                    dist.all_reduce(buf)
                torch.cuda.synchronize(dev)
                dist.barrier()
                times = []
                for _ in range(ITERS):
                    torch.cuda.synchronize(dev)
                    t0 = time.perf_counter()
                    dist.all_reduce(buf)
                    torch.cuda.synchronize(dev)
                    times.append(time.perf_counter() - t0)
                avg, mn = sum(times) / len(times), min(times)
            elif collective == "sendrecv":
                # Blocking ping-pong: rank 0 sends then receives, rank 1
                # mirrors. Round-trip halved is the one-way activation-transfer
                # cost -- exactly one PP stage-boundary hand-off per token.
                peer = 1 - rank
                for _ in range(WARMUP):
                    if rank == 0:
                        dist.send(buf, dst=peer)
                        dist.recv(buf, src=peer)
                    else:
                        dist.recv(buf, src=peer)
                        dist.send(buf, dst=peer)
                torch.cuda.synchronize(dev)
                dist.barrier()
                times = []
                for _ in range(ITERS):
                    torch.cuda.synchronize(dev)
                    t0 = time.perf_counter()
                    if rank == 0:
                        dist.send(buf, dst=peer)
                        dist.recv(buf, src=peer)
                    else:
                        dist.recv(buf, src=peer)
                        dist.send(buf, dst=peer)
                    torch.cuda.synchronize(dev)
                    times.append((time.perf_counter() - t0) / 2.0)  # one way
                avg, mn = sum(times) / len(times), min(times)
            else:
                raise ValueError(f"unknown collective {collective!r}")
            results.append((size, avg, mn))
            del buf
        # NCCL selects its transport lazily, on the first collective, so read
        # the log only after the sweep has actually moved data.
        try:
            with open(debug_path, encoding="utf-8", errors="replace") as handle:
                evidence = "".join(line for line in handle if "NET/" in line)
        except OSError:
            evidence = ""
        return _transport_label(debug_path), results, evidence


def _run(
    collective: str,
    head_ip: str,
    worker_ip: str,
    port: int,
    sizes: list[int] | None = None,
) -> tuple[str, list[tuple[int, float, float]]]:
    sizes = SIZES if sizes is None else sizes
    remotes = []
    for rank, ip in enumerate([head_ip, worker_ip]):
        fn = ray.remote(
            num_cpus=0, num_gpus=1, max_calls=1, resources={f"node:{ip}": 0.001}
        )(_worker)
        remotes.append(
            fn.remote(rank, 2, head_ip, ip, port, collective, sizes)
        )
    try:
        all_results = ray.get(remotes, timeout=RANK_SWEEP_TIMEOUT_SECONDS)
    except (Exception, KeyboardInterrupt) as error:
        for ref in remotes:
            ray.cancel(ref, force=True)
        if isinstance(error, GetTimeoutError):
            raise SystemExit(
                f"[microbench] {collective} tasks timed out after {RANK_SWEEP_TIMEOUT_SECONDS}s"
            ) from error
        raise
    for rank, (label, rank_results, evidence) in enumerate(all_results):
        sys.stderr.write(f"[microbench] {collective} rank {rank} observed {label}\n{evidence}")
        if [row[0] for row in rank_results] != sizes:
            raise SystemExit(
                f"[microbench] a rank returned an incomplete {collective} sweep")
        if any(not (math.isfinite(avg) and math.isfinite(minimum)
                    and 0 < minimum <= avg)
               for _, avg, minimum in rank_results):
            raise SystemExit(f"[microbench] invalid {collective} timings")
    labels = [result[0] for result in all_results]
    if (len(set(labels)) != 1 or any(label.endswith("?") or label == "mixed"
                                    for label in labels)):
        raise SystemExit(
            f"[microbench] both ranks must verify the same transport; got {labels}")
    return labels[0], all_results[0][1]


def main() -> int:
    if os.environ.get("SINGLE_NODE_ONLY") == "1":
        sys.stderr.write(
            "[microbench] interconnect benchmarking requires dual-node execution\n"
        )
        return 2
    if not 3 <= len(sys.argv) <= 5:
        sys.stderr.write(
            'usage: ray_interconnect_bench.py HEAD_IP WORKER_IP [PORT ["BYTES ..."]]\n')
        return 2
    head_ip, worker_ip = sys.argv[1:3]
    try:
        port = int(sys.argv[3]) if len(sys.argv) > 3 else 29518
        sizes = [int(size) for size in sys.argv[4].split()] if len(sys.argv) > 4 else SIZES
    except ValueError as exc:
        sys.stderr.write(f"[microbench] invalid numeric argument: {exc}\n")
        return 2
    if not 1 <= port <= 65535:
        sys.stderr.write("[microbench] PORT must be in [1, 65535]\n")
        return 2
    if (not sizes or len(sizes) != len(set(sizes))
            or any(not 0 < size < 1 << 63 or size % FLOAT32_BYTES for size in sizes)):
        sys.stderr.write("[microbench] sizes must be unique positive multiples of 4 bytes within int64\n")
        return 2

    ray.init(address="auto", log_to_driver=True)
    alive = sorted(
        node["NodeManagerAddress"] for node in ray.nodes()
        if node.get("Alive") and node.get("Resources", {}).get("GPU", 0) > 0
    )
    expected = sorted([head_ip, worker_ip])
    if head_ip == worker_ip or not set(expected).issubset(alive):
        sys.stderr.write(
            f"[microbench] expected Ray GPU pair {expected}, got {alive}\n")
        return 1
    sys.stderr.write(f"[microbench] interconnect nodes in rank order: {head_ip} {worker_ip}\n")

    probes = []
    for ip in [head_ip, worker_ip]:
        probe = ray.remote(num_cpus=0, resources={f"node:{ip}": 0.001})(
            _gpu_processes)
        probes.append(probe.remote())
    try:
        processes = ray.get(probes, timeout=60)
    except GetTimeoutError:
        for ref in probes:
            ray.cancel(ref, force=True)
        sys.stderr.write("[microbench] timed out checking both GPUs for idleness\n")
        return 1
    busy = [
        f"{ip}: {', '.join(lines)}"
        for ip, lines in zip([head_ip, worker_ip], processes)
        if lines
    ]
    if busy:
        sys.stderr.write(
            "[microbench] both GPUs must be idle; compute processes found: "
            + "; ".join(busy) + "\n")
        return 1

    print("collective,transport,bytes,avg_s,min_s,algbw_GBps,busbw_GBps")
    transport_seen = None
    for collective in ("allreduce", "sendrecv"):
        transport, results = _run(
            collective, head_ip, worker_ip, port, sizes
        )
        transport_seen = transport
        reported_sizes = {max(sizes), GIBIBYTE_BYTES}
        for size, avg, mn in results:
            bw = size / avg / 1e9
            print(f"{collective},{transport},{size},{avg:.6e},{mn:.6e},"
                  f"{bw:.3f},{bw:.3f}")
            if size in reported_sizes:
                sys.stderr.write(f"[microbench] {collective} ({transport}): {size} B {bw:.2f} GB/s\n")
    sys.stderr.write(
        f"[microbench] transport measured: {transport_seen}. To compare, "
        "restart Ray on BOTH nodes under a different NCCL_IB_DISABLE / "
        "socket-thread setting and rerun.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
