from __future__ import annotations

import csv
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock

import yaml


ROOT = Path(__file__).resolve().parents[1]


def load_microbench(name: str) -> ModuleType:
    ray = ModuleType("ray")
    ray.util = SimpleNamespace(get_node_ip_address=lambda: "10.10.10.1")
    exceptions = ModuleType("ray.exceptions")
    exceptions.GetTimeoutError = type("GetTimeoutError", (Exception,), {})
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"ray": ray, "ray.exceptions": exceptions}):
        spec.loader.exec_module(module)
    return module


class TransportEvidenceTests(unittest.TestCase):
    def test_allreduce_main_sweeps_large_payloads_and_checks_one_gibibyte_bandwidth(self) -> None:
        expected_sizes: list[int] = [1 << exponent for exponent in (20, 25, 28, 30, 32, 33, 34, 35)]
        for sizes, one_gibibyte_bandwidth, expected_status in (
            (expected_sizes, 20e9, 0), (expected_sizes, 8e9, 1),
            ([64, 32], 8e9, 0), ([1 << 30, 32], 8e9, 1),
        ):
            with self.subTest(sizes=sizes, one_gibibyte_bandwidth=one_gibibyte_bandwidth):
                benchmark = load_microbench("ray_allreduce_bench")
                timings: list[tuple[int, float, float]] = []
                for size in sizes:
                    bandwidth = one_gibibyte_bandwidth if size == 1 << 30 else 20e9
                    duration = size / bandwidth
                    timings.append((size, duration, duration))
                remote_call = mock.Mock()
                benchmark.ray.init = mock.Mock()
                benchmark.ray.nodes = mock.Mock(return_value=[
                    {"NodeManagerAddress": address, "Alive": True, "Resources": {"GPU": 1}}
                    for address in ("10.10.10.1", "10.10.10.2")
                ])
                benchmark.ray.remote = mock.Mock(
                    return_value=mock.Mock(return_value=SimpleNamespace(remote=remote_call))
                )
                benchmark.ray.get = mock.Mock(side_effect=[
                    [[], []], [("IB", timings, ""), ("IB", timings, "")],
                ])
                output = io.StringIO()
                diagnostics = io.StringIO()
                arguments = ["ray_allreduce_bench.py", "10.10.10.1 10.10.10.2"]
                if sizes != expected_sizes:
                    arguments.extend(["29517", "16", " ".join(map(str, sizes))])
                with (
                    mock.patch.object(sys, "argv", arguments),
                    mock.patch.dict(os.environ, {"NCCL_IB_DISABLE": "0", "SINGLE_NODE_ONLY": "0"}),
                    mock.patch("sys.stdout", output),
                    mock.patch("sys.stderr", diagnostics),
                ):
                    self.assertEqual(benchmark.main(), expected_status)
                published_sizes = [int(row["bytes"]) for row in csv.DictReader(io.StringIO(output.getvalue()))]
                self.assertEqual(published_sizes, sizes)
                self.assertEqual(remote_call.call_args.args[5], sizes)
                if sizes == expected_sizes:
                    self.assertIn("32GiB bus bandwidth", diagnostics.getvalue())
                if 1 << 30 not in sizes:
                    self.assertIn("acceptance check skipped", diagnostics.getvalue())

    def test_interconnect_rejects_rank_missing_largest_payload(self) -> None:
        benchmark = load_microbench("ray_interconnect_bench")
        self.assertEqual(benchmark.SIZES, [1 << exponent for exponent in (20, 25, 28, 30, 32, 33, 34, 35)])
        sizes = [32, 4096]
        timings: list[tuple[int, float, float]] = [
            (size, 0.001, 0.001) for size in sizes
        ]
        benchmark.ray.remote = mock.Mock(
            return_value=mock.Mock(return_value=SimpleNamespace(remote=mock.Mock()))
        )
        benchmark.ray.get = mock.Mock(return_value=[
            ("roce", timings, ""), ("roce", timings[:-1], ""),
        ])
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaisesRegex(SystemExit, "incomplete"):
            benchmark._run("sendrecv", "10.10.10.1", "10.10.10.2", 29518, sizes)

    def test_workers_initialize_nccl_and_clean_up_channel_logs(self) -> None:
        node_ip = "10.10.10.1"
        for name, arguments, expected_transport in (
            ("ray_allreduce_bench", (0, 3, node_ip, node_ip, 29517, [8], 1, 0), "IB"),
            ("ray_interconnect_bench", (1, 2, node_ip, node_ip, 29518, "sendrecv"), "roce"),
        ):
            with self.subTest(name=name):
                benchmark = load_microbench(name)
                torch = ModuleType("torch")
                distributed = ModuleType("torch.distributed")
                torch.distributed = distributed
                torch.device = mock.Mock()
                torch.ones = mock.Mock()
                torch.float32 = object()
                torch.cuda = SimpleNamespace(synchronize=mock.Mock())
                distributed.destroy_process_group = mock.Mock()
                distributed.all_reduce = mock.Mock()
                distributed.barrier = mock.Mock()
                distributed.send = mock.Mock()
                distributed.recv = mock.Mock()

                def initialize(backend: str, **options: object) -> None:
                    self.assertEqual(backend, "nccl")
                    self.assertEqual(options["world_size"], arguments[1])
                    self.assertEqual(os.environ["NCCL_DEBUG"], "INFO")
                    Path(os.environ["NCCL_DEBUG_FILE"]).write_text("via NET/IB\n")

                distributed.init_process_group = initialize
                with (
                    mock.patch.dict(sys.modules, {
                        "ray": benchmark.ray, "torch": torch, "torch.distributed": distributed,
                    }),
                    mock.patch.dict(os.environ),
                    mock.patch.object(benchmark, "SIZES", [8], create=True),
                ):
                    transport, rows, evidence = benchmark._worker(*arguments)
                    self.assertFalse(Path(os.environ["NCCL_DEBUG_FILE"]).parent.exists())
                self.assertEqual(transport, expected_transport)
                self.assertEqual([row[0] for row in rows], [8])
                self.assertEqual(evidence, "via NET/IB\n")
                distributed.destroy_process_group.assert_called_once()

    def test_plugin_discovery_is_not_channel_evidence_and_mixed_is_rejected(self):
        allreduce = load_microbench("ray_allreduce_bench")
        interconnect = load_microbench("ray_interconnect_bench")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"NCCL_IB_DISABLE": "0"}):
            log = Path(tmp) / "nccl.log"
            log.write_text("NCCL INFO NET/IB : Using [0]roce0:1/RoCE\n")
            self.assertEqual(allreduce._transport_label(str(log)), "unknown")
            self.assertEqual(interconnect._transport_label(str(log)), "roce?")
            log.write_text("via NET/IB/0/GDRDMA\nvia NET/Socket/0\n")
            self.assertEqual(allreduce._transport_label(str(log)), "mixed")
            self.assertEqual(interconnect._transport_label(str(log)), "mixed")
            log.write_text("via NET/Socket/0\n")
            self.assertEqual(allreduce._transport_label(str(log)), "Socket")
            with mock.patch.dict(os.environ, {"NCCL_NSOCKS_PERTHREAD": "4", "NCCL_SOCKET_NTHREADS": "4"}):
                self.assertEqual(interconnect._transport_label(str(log)), "tcp-tuned-x16")

    def test_allreduce_requires_both_ranks_and_uses_slower_rank(self):
        bench = load_microbench("ray_allreduce_bench")
        fast = [(8, 0.00002, 0.00001), (1024, 0.00004, 0.00003)]
        slow = [(8, 0.00004, 0.00003), (1024, 0.00008, 0.00006)]
        self.assertEqual(bench._validated_results([("IB", fast), ("IB", slow)], [8, 1024], "IB"), slow)
        for rows in (
            [("IB", fast), ("Socket", slow)],
            [("IB", fast), ("unknown", slow)],
            [("IB", fast), ("IB", slow[:-1])],
            [("IB", fast), ("IB", [(8, float("nan"), 0.1), slow[1]])],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                bench._validated_results(rows, [8, 1024], "IB")

    def test_allreduce_checks_every_discovered_rank(self) -> None:
        benchmark = load_microbench("ray_allreduce_bench")
        readings = [(8, 0.001, 0.0001)]
        slow_readings = [(8, 0.002, 0.0002)]
        results = [("IB", readings)] * 3 + [("IB", slow_readings)]
        self.assertEqual(benchmark._validated_results(results, [8], "IB", 4), slow_readings)
        with self.assertRaises(ValueError):
            benchmark._validated_results(results[:3], [8], "IB", 4)
        with self.assertRaises(ValueError):
            benchmark._validated_results(results[:3] + [("Socket", slow_readings)], [8], "IB", 4)

    def test_interconnect_rejects_unverified_or_disagreeing_ranks(self):
        bench = load_microbench("ray_interconnect_bench")
        rows = [(size, 0.00002, 0.00001) for size in bench.SIZES]
        bench.ray.remote = mock.Mock(return_value=lambda _: SimpleNamespace(remote=lambda *args: object()))
        for labels in (("roce", "tcp"), ("roce", "roce?"), ("mixed", "mixed")):
            bench.ray.get = mock.Mock(return_value=[(label, rows, "") for label in labels])
            with self.subTest(labels=labels), mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                bench._run(
                    "allreduce", "10.10.10.1", "10.10.10.2",
                    29518,
                )


class ConnectXPreflightTests(unittest.TestCase):
    def setUp(self: ConnectXPreflightTests) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls"
        self.env = dict(os.environ)
        for variable in ("RAY_ADDRESS", "RAY_NODE_IP", "RAY_PORT", "NCCL_SOCKET_IFNAME",
                         "GLOO_SOCKET_IFNAME", "NCCL_IB_HCA", "CAMPAIGN_RAY_RUNTIME_SHA256"):
            self.env.pop(variable, None)
        self.env.update(
            PATH=f"{self.bin}:{os.environ['PATH']}",
            DGX_SPARK_ENV_LOADED="1",
            CLUSTER_CONFIG=str(self.root / "absent-old-config.yaml"),
            CX_IFACE="cx0,cx1",
            MOCK_HOSTNAME="lab-alpha",
            NCCL_IB_DISABLE="0",
            HF_CACHE=str(self.root / "hf-cache"),
            RESOURCE_PROC_ROOT=str(self.root / "proc"),
            CALL_LOG=str(self.calls),
        )
        (self.root / "proc").mkdir()
        self.command("hostname", '[[ "${1:-}" == "-s" ]] || exit 2; echo "$MOCK_HOSTNAME"')
        self.command("ip", '''case "$*" in
          '-4 -o addr show dev cx0')
            if [[ "${MOCK_WRONG_ADDRESS:-0}" == 1 ]]; then echo '1: cx0 inet 10.10.10.9/24';
            else echo '1: cx0 inet 10.10.10.1/24'; fi;;
          '-4 -o addr show dev cx1') echo '2: cx1 inet 10.10.11.1/24';;
          '-o link show dev cx0')
            if [[ "${MOCK_LINK_DOWN:-0}" == 1 ]]; then echo '1: cx0: <NO-CARRIER> state DOWN';
            else echo '1: cx0: <UP,LOWER_UP> state UP'; fi;;
          '-o link show dev cx1') echo '2: cx1: <UP,LOWER_UP> state UP';;
          '-4 route get 10.10.10.2 from 10.10.10.1')
            [[ "${MOCK_ROUTE_FAIL:-0}" != 1 ]] || exit 1
            echo "10.10.10.2 from 10.10.10.1 dev ${MOCK_ROUTE_IFACE_RAIL0:-cx0} uid 1001";;
          '-4 route get 10.10.10.1 from 10.10.10.2')
            echo '10.10.10.1 from 10.10.10.2 dev mlx1 uid 1001';;
          '-4 route get 10.10.11.2 from 10.10.11.1')
            echo "10.10.11.2 from 10.10.11.1 dev ${MOCK_ROUTE_IFACE_RAIL1:-cx1} uid 1001";;
          '-s link show '*) echo counters;;
          *) exit 1;; esac''')
        self.command("ping", 'printf "ping %s\\n" "$*" >> "$CALL_LOG"; [[ "${MOCK_PING_FAIL:-0}" != 1 ]]')
        self.command("rdma", '''[[ "${MOCK_RDMA_QUERY_FAIL:-0}" != 1 ]] || exit 1
          [[ "${MOCK_NO_RDMA:-0}" != 1 ]] || exit 0
          echo "link roce0/1 state ${MOCK_RDMA0_STATE:-ACTIVE} physical_state ${MOCK_RDMA0_PHYSICAL_STATE:-LINK_UP} netdev ${MOCK_RDMA0_NETDEV:-cx0}"
          if [ "${MOCK_MISSING_RAIL:-0}" != 1 ]; then
            echo 'link roce1/1 state ACTIVE physical_state LINK_UP netdev cx1'
          fi''')
        self.command("docker", 'echo docker >> "$CALL_LOG"; exit 99')

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    def run_script(self, name, *args, **env):
        return subprocess.run(["bash", str(ROOT / "scripts" / name), *args],
                              env=dict(self.env, **env), capture_output=True, text=True, timeout=10)

    def _start_script(
        self: ConnectXPreflightTests,
        script_name: str,
        *arguments: str,
        **environment: str,
    ) -> subprocess.Popen[str]:
        return subprocess.Popen(
            ["bash", str(ROOT / "scripts" / script_name), *arguments],
            cwd=ROOT,
            env=dict(self.env, **environment),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _wait_for_file(
        self: ConnectXPreflightTests,
        path: Path,
        process: subprocess.Popen[str],
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if path.is_file():
                return
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                self.fail(
                    f"script exited before creating {path.name}:\n{stdout}{stderr}"
                )
            time.sleep(0.01)
        self.fail(f"timed out waiting for {path.name}")

    def _wait_for_log_line(
        self: ConnectXPreflightTests,
        path: Path,
        previous_line_count: int,
        process: subprocess.Popen[str],
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if path.is_file() and len(path.read_text().splitlines()) > previous_line_count:
                return
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                self.fail(
                    f"script exited before writing to {path.name}:\n{stdout}{stderr}"
                )
            time.sleep(0.01)
        self.fail(f"timed out waiting for a new line in {path.name}")

    def _wait_for_resource_lock_release(
        self: ConnectXPreflightTests,
        lock_path: Path,
        process: subprocess.Popen[str],
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            lock_probe = subprocess.run(
                ["flock", "-n", str(lock_path), "true"],
                capture_output=True,
                text=True,
                check=False,
            )
            if lock_probe.returncode == 0:
                return
            if lock_probe.returncode != 1:
                self.fail(f"flock probe failed: {lock_probe.stderr}")
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                self.fail(
                    f"script exited while holding its resource lock:\n{stdout}{stderr}"
                )
            time.sleep(0.01)
        self.fail(f"resource lock remained held at {lock_path}")

    def _assert_resource_lock_held(
        self: ConnectXPreflightTests,
        lock_path: Path,
    ) -> None:
        lock_probe = subprocess.run(
            ["flock", "-n", str(lock_path), "true"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            lock_probe.returncode,
            1,
            f"expected {lock_path} to remain locked; {lock_probe.stderr}",
        )

    def _configure_launch_fixture(
        self: ConnectXPreflightTests,
        *,
        server_becomes_ready: bool = True,
    ) -> tuple[Path, Path, Path, Path, Path, Path]:
        server_started = self.root / "mock-server-started"
        allow_api_ready = self.root / "mock-allow-api-ready"
        api_ready = self.root / "mock-api-ready"
        api_probed = self.root / "mock-api-probed"
        server_stop = self.root / "mock-server-stop"
        api_responses = self.root / "mock-api-responses"
        ray_cache = self.root / "ray cache"
        ray_cache.mkdir()

        self.env.update(
            BASE_URL="http://127.0.0.1:8000",
            MOCK_API_RESPONSES=str(api_responses),
            CAMPAIGN_LOCK_FILE=str(self.root / "resource.lock"),
            LAUNCH_READY_TIMEOUT="1800",
            MOCK_ALLOW_API_READY_FILE=str(allow_api_ready),
            MOCK_MEMORY_GIB="100.0",
            MOCK_SERVER_BECOMES_READY="1" if server_becomes_ready else "0",
            MOCK_API_PROBED_FILE=str(api_probed),
            MOCK_SERVER_STARTED_FILE=str(server_started),
            MOCK_SERVER_STOP_FILE=str(server_stop),
            MOCK_API_READY_FILE=str(api_ready),
            MOCK_RAY_CACHE=str(ray_cache),
        )
        self.command("sleep", "exec /bin/sleep 0.01")
        self.command("curl", """
        if [[ -f "$MOCK_API_READY_FILE" ]]; then
          echo '200 GET /v1/models' >> "$MOCK_API_RESPONSES"
          : > "$MOCK_API_PROBED_FILE"
          exit 0
        fi
        echo '503 GET /v1/models' >> "$MOCK_API_RESPONSES"
        exit 22
        """)
        self.command("python3", '''if [[ "$1" == "-" ]]; then
          script="$(cat)"
          if [[ "$script" == *"MemAvailable"* ]]; then
            memory_gib="$MOCK_MEMORY_GIB"
            needed_gib="$(awk -v util="$GPU_UTIL" -v memory="$memory_gib" \
              'BEGIN {printf "%.1f", util * memory}')"
            printf '[launch]   free %s (available %s) of %s GiB, need %s GiB: ok\\n' \
              "$memory_gib" "$memory_gib" "$memory_gib" "$needed_gib"
            exit 0
          fi
          printf '%s\\n' "$script" | /usr/bin/python3 "$@"
          exit $?
        fi
        exec /usr/bin/python3 "$@"''')
        self.command("docker", '''script_input=""
        if [[ ! -t 0 ]]; then
          script_input="$(cat)"
        fi
        if [[ "$script_input" == *"Emit canonical runtime facts"* ]]; then
          /usr/bin/python3 -c 'import json, sys; print(json.dumps([{"node_ip": f"192.0.2.{index + 1}"} for index in range(int(sys.argv[1]))]))' "${@: -1}"
          exit 0
        fi
        case "$*" in
          *'vllm serve'*)
            printf '%s\\n' "$@" > "$CALL_LOG"
            rm -f "$MOCK_API_READY_FILE"
            rm -f "$MOCK_API_PROBED_FILE"
            : > "$MOCK_SERVER_STARTED_FILE"
            if [[ "$MOCK_SERVER_BECOMES_READY" != "1" ]]; then exit 0; fi
            while [[ ! -e "$MOCK_ALLOW_API_READY_FILE" ]]; do /bin/sleep 0.01; done
            : > "$MOCK_API_READY_FILE"
            while [[ ! -e "$MOCK_API_PROBED_FILE" || ! -e "$MOCK_SERVER_STOP_FILE" ]]; do
              /bin/sleep 0.01
            done
            ;;
          'ps --format {{.Names}}') printf '%s\\n' "$VLLM_CONTAINER";;
          'top '*) printf 'PID COMMAND\\n';;
          'inspect -f {{.State.Running}} '*) echo true;;
          'container inspect --format '*) printf '%s\\n' "$MOCK_RAY_CACHE";;
          *'ray status'*) printf 'Active:\\n';;
          *'--ray'*) printf '[resources] active Ray nodes are idle\n';;
          *'printenv BENCH_RAY_ROLE'*) echo head;;
          *'GPU_UTIL='*)
            for argument in "$@"; do
              if [[ "$argument" == GPU_UTIL=* ]]; then
                gpu_util="${argument#GPU_UTIL=}"
              fi
            done
            [[ -n "${gpu_util:-}" ]] || exit 99
            needed_gib="$(awk -v util="$gpu_util" -v memory="$MOCK_MEMORY_GIB" \
              'BEGIN {printf "%.1f", util * memory}')"
            printf '[launch]   node %s: free %s (available %s) of %s GiB, need %s GiB: ok\\n' \
              "192.0.2.1" "$MOCK_MEMORY_GIB" "$MOCK_MEMORY_GIB" \
              "$MOCK_MEMORY_GIB" "$needed_gib"
            printf '[launch]   node %s: free %s (available %s) of %s GiB, need %s GiB: ok\\n' \
              "192.0.2.2" "$MOCK_MEMORY_GIB" "$MOCK_MEMORY_GIB" \
              "$MOCK_MEMORY_GIB" "$needed_gib";;
          *'EXPECTED_RAY_IPS='*) printf '[launch] pinned caches OK\n';;
          *'/tmp/cache_access_probe.py'*) exit 0;;
          *) exit 99;;
        esac''')
        return (
            server_started,
            allow_api_ready,
            api_ready,
            api_probed,
            server_stop,
            api_responses,
        )

    def test_local_fabric_checks_interfaces_and_selected_rdma_ports(self) -> None:
        result = self.run_script("verify_connectx.sh", NCCL_IB_HCA="roce0:1,roce1:1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("roce1/1", result.stdout)
        result = self.run_script(
            "verify_connectx.sh", NCCL_IB_HCA="roce0:1,roce1:1", MOCK_MISSING_RAIL="1"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no active local RDMA port", result.stderr)

    def test_tcp_requires_only_the_explicit_local_socket_interfaces(self) -> None:
        result = self.run_script(
            "verify_connectx.sh", CX_IFACE="cx0", NCCL_IB_DISABLE="1", MOCK_NO_RDMA="1"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_script("verify_connectx.sh", CX_IFACE="missing", NCCL_IB_DISABLE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires a local IPv4 address", result.stderr)

    def test_worker_requires_a_valid_join_endpoint_before_docker(self) -> None:
        for endpoint in ("", "192.0.2.10", "192.0.2.10:70000", "host;bad:6379"):
            with self.subTest(endpoint=endpoint):
                result = self.run_script("start_ray.sh", "worker", endpoint)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("head address", result.stderr)
                self.assertFalse(self.calls.exists())

    def test_invalid_scheduler_limit_fails_before_host_or_docker_operations(self):
        for value in ("0", "-1", "4.5", "abc"):
            result = self.run_script("launch_server.sh", MAX_NUM_SEQS=value)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("MAX_NUM_SEQS must be a positive integer", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_invalid_gpu_util_fails_before_host_or_docker_operations(self) -> None:
        for value in ("0", "1.1", "nan", "inf", "invalid"):
            with self.subTest(value=value):
                result = self.run_script("launch_server.sh", GPU_UTIL=value)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("GPU_UTIL must satisfy 0 < value <= 1", result.stderr)
                self.assertFalse(self.calls.exists())

    def test_campaign_matrix_emits_run_wide_memory_fraction(
        self: ConnectXPreflightTests,
    ) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "models_for_config.py"),
                str(ROOT / "configs" / "default" / "models.yaml"),
                "single",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        fractions = {line.split("|")[4] for line in result.stdout.splitlines()}
        models_config = yaml.safe_load((ROOT / "configs" / "default" / "models.yaml").read_text())
        self.assertEqual(fractions, {str(models_config["gpu_util_default"])})

    def test_gpu_memory_fraction_and_scheduler_limit_reach_all_serving_modes(
        self: ConnectXPreflightTests,
    ) -> None:
        (
            server_started,
            allow_api_ready,
            api_ready,
            api_probed,
            server_stop,
            api_responses,
        ) = self._configure_launch_fixture()
        for config, tensor, pipeline in (("single", "1", "1"), ("tp2", "2", "1"),
                                         ("pp3", "1", "3"), ("tp3", "3", "1"), ("tp2pp2", "2", "2")):
            server_started.unlink(missing_ok=True)
            allow_api_ready.unlink(missing_ok=True)
            api_ready.unlink(missing_ok=True)
            api_probed.unlink(missing_ok=True)
            server_stop.unlink(missing_ok=True)
            response_start = (
                len(api_responses.read_text().splitlines())
                if api_responses.exists()
                else 0
            )
            process = self._start_script(
                "launch_server.sh",
                config,
                MAX_NUM_SEQS="4",
                SINGLE_CONTAINER="ray",
                GPU_UTIL="0.85",
                HF_CACHE="",
            )
            try:
                self._wait_for_file(server_started, process)
                self._assert_resource_lock_held(
                    Path(self.env["CAMPAIGN_LOCK_FILE"])
                )
                self._wait_for_log_line(api_responses, response_start, process)
                responses_before_ready = api_responses.read_text().splitlines()[
                    response_start:
                ]
                self.assertTrue(
                    any(response.startswith("503 GET ")
                        for response in responses_before_ready),
                    responses_before_ready,
                )
                allow_api_ready.touch()
                self._wait_for_file(api_probed, process)
                self.assertTrue(api_ready.is_file())
                self.assertIsNone(process.poll())
                self._wait_for_resource_lock_release(
                    Path(self.env["CAMPAIGN_LOCK_FILE"]), process
                )
                args = self.calls.read_text().splitlines()
                gpu_memory_index = args.index("--gpu-memory-utilization")
                self.assertEqual(args[gpu_memory_index + 1], "0.85")
                max_num_seqs_index = args.index("--max-num-seqs")
                self.assertEqual(args[max_num_seqs_index + 1], "4")
                self.assertEqual(args[args.index("--tensor-parallel-size") + 1], tensor)
                self.assertEqual(args[args.index("--pipeline-parallel-size") + 1], pipeline)
                # FlashInfer autotune is off by default in every mode; the
                # mock rewrites the call log for each serve command.
                self.assertEqual(args.count("--no-enable-flashinfer-autotune"), 1)
            finally:
                allow_api_ready.touch()
                server_stop.touch()
                stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stdout + stderr)
            self.assertIn("API ready; released the resource lock", stdout)
            new_responses = api_responses.read_text().splitlines()[response_start:]
            self.assertTrue(
                any(response == "200 GET /v1/models"
                    for response in new_responses),
                new_responses,
            )
            self.assertTrue(api_probed.is_file())
        self.assertTrue((Path(self.env["MOCK_RAY_CACHE"]) / "hub").is_dir())

    def test_preflight_rejects_a_conflicting_ray_cache_before_launch(
        self: ConnectXPreflightTests,
    ) -> None:
        configured_cache = Path(self.env["HF_CACHE"])
        configured_cache.mkdir()
        mounted_cache = self.root / "ray cache"
        mounted_cache.mkdir()
        self.command("docker", '''printf '%s\\n' "$1 $2" >> "$CALL_LOG"
          case "$1 $2" in
            'image inspect') exit 0;;
            'container inspect') printf '%s\\n' "$MOCK_RAY_CACHE";;
            *) exit 99;;
          esac''')
        result = self.run_script(
            "preflight.sh", MOCK_RAY_CACHE=str(mounted_cache),
            OUT_DIR=str(self.root / "campaign"),
            CAMPAIGN_LOCK_FILE=str(self.root / "resource.lock"),
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"HF_CACHE={configured_cache} conflicts", result.stderr)
        self.assertIn(str(mounted_cache), result.stderr)
        self.assertEqual(
            self.calls.read_text().splitlines(), ["image inspect", "container inspect"],
        )

    def test_direct_launch_defaults_gpu_memory_fraction_to_80_percent(
        self: ConnectXPreflightTests,
    ) -> None:
        (
            server_started,
            allow_api_ready,
            api_ready,
            api_probed,
            server_stop,
            api_responses,
        ) = self._configure_launch_fixture()
        response_start = 0
        process = self._start_script(
            "launch_server.sh",
            "single",
            SINGLE_CONTAINER="ray",
            GPU_UTIL="",
            HF_CACHE=self.env["MOCK_RAY_CACHE"],
        )
        try:
            self._wait_for_file(server_started, process)
            self._assert_resource_lock_held(Path(self.env["CAMPAIGN_LOCK_FILE"]))
            self._wait_for_log_line(api_responses, response_start, process)
            self.assertTrue(
                any(
                    response.startswith("503 GET ")
                    for response in api_responses.read_text().splitlines()
                )
            )
            allow_api_ready.touch()
            self._wait_for_file(api_probed, process)
            self.assertIsNone(process.poll())
            self._wait_for_resource_lock_release(
                Path(self.env["CAMPAIGN_LOCK_FILE"]), process
            )
            args = self.calls.read_text().splitlines()
            gpu_memory_index = args.index("--gpu-memory-utilization")
            self.assertEqual(args[gpu_memory_index + 1], "0.80")
        finally:
            allow_api_ready.touch()
            server_stop.touch()
            stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, stdout + stderr)
        self.assertIn("API ready; released the resource lock", stdout)
        self.assertTrue(api_ready.is_file())
        self.assertTrue(api_probed.is_file())
        self.assertTrue(
            any(
                response == "200 GET /v1/models"
                for response in api_responses.read_text().splitlines()
            )
        )

    def test_flashinfer_autotune_opt_in_keeps_vllm_default(
        self: ConnectXPreflightTests,
    ) -> None:
        (
            server_started,
            allow_api_ready,
            _api_ready,
            api_probed,
            server_stop,
            _api_responses,
        ) = self._configure_launch_fixture()
        process = self._start_script(
            "launch_server.sh",
            "pp2",
            FLASHINFER_AUTOTUNE="1",
            HF_CACHE=self.env["MOCK_RAY_CACHE"],
        )
        try:
            self._wait_for_file(server_started, process)
            allow_api_ready.touch()
            self._wait_for_file(api_probed, process)
            args = self.calls.read_text().splitlines()
            self.assertIn("--pipeline-parallel-size", args)
            self.assertNotIn("--no-enable-flashinfer-autotune", args)
        finally:
            allow_api_ready.touch()
            server_stop.touch()
            stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, stdout + stderr)

    def test_flashinfer_autotune_rejects_invalid_values_before_docker(self):
        for value in ("yes", "2", "true"):
            with self.subTest(value=value):
                self.calls.write_text("")
                result = self.run_script(
                    "launch_server.sh", "pp2", FLASHINFER_AUTOTUNE=value
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("FLASHINFER_AUTOTUNE must be 0 or 1", result.stderr)
                self.assertNotIn("docker", self.calls.read_text().split())

    def test_direct_launch_rejects_server_exit_before_api_readiness(
        self: ConnectXPreflightTests,
    ) -> None:
        (
            _server_started,
            _allow_api_ready,
            api_ready,
            api_probed,
            _server_stop,
            api_responses,
        ) = self._configure_launch_fixture(server_becomes_ready=False)
        result = self.run_script(
            "launch_server.sh",
            "single",
            SINGLE_CONTAINER="ray",
            HF_CACHE=self.env["MOCK_RAY_CACHE"],
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("server command exited before the API became ready", result.stderr)
        self.assertNotIn("API ready; released the resource lock", result.stdout)
        self.assertFalse(api_ready.exists())
        self.assertFalse(api_probed.exists())
        self.assertIn("503 GET /v1/models", api_responses.read_text())

    def _configure_cache_fixture(self: ConnectXPreflightTests) -> None:
        archive = self.root / "archive"
        (archive / "hub").mkdir(parents=True)
        Path(self.env["HF_CACHE"]).mkdir()
        self.env.update(
            HF_ARCHIVE=str(archive), MOCK_RAY_CACHE=self.env["HF_CACHE"],
            CAMPAIGN_LOCK_FILE=str(self.root / "resource.lock"),
            MODELS_YAML=str(ROOT / "configs/nvfp4/models-nodes3.yaml"),
            MODEL_LABELS="llama3.1-8b-nvfp4", RESOURCE_WAIT_TIMEOUT_SECONDS="0",
            SINGLE_NODE_ONLY="0", PURGE_WORKER="", RAY_CLUSTER_NODE_COUNT="0",
            PURGE_WEIGHTS="1", DRY_RUN="0",
        )
        self.command("docker", r'''printf '%s\n' "$@" >> "$CALL_LOG"
          case "$*" in
            *'ray status'*) [[ "${MOCK_RAY_DOWN:-0}" == 0 ]] && echo 'Active:';;
            'container inspect '*) echo "$MOCK_RAY_CACHE";;
            'inspect -f '*) echo true;;
            *'--ray'*)
              if [[ "${MOCK_BUSY:-0}" == 1 ]]; then echo '[resources] BUSY'; exit 1; fi;;
            'exec -i '*)
              echo '[{"node_ip":"10.65.0.129"},{"node_ip":"10.65.0.130"},{"node_ip":"10.65.0.131"}]';;
            'ps '*|'cp '*|'run '*|'exec -e '*) ;;
            *) exit 99;;
          esac''')

    def test_archive_is_read_only_for_staging_and_absent_from_purge(self) -> None:
        self._configure_cache_fixture()
        archive = self.env["HF_ARCHIVE"]
        for arguments in (("all", "--archive-only"), ("all",)):
            self.calls.write_text("")
            result = self.run_script("predownload.sh", *arguments)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            mounts = self.calls.read_text().splitlines()
            self.assertEqual([line for line in mounts if archive in line], [f"{archive}:/hf-archive:ro"])
            self.assertEqual(f"{self.env['HF_CACHE']}:/hf-cache" in mounts, len(arguments) == 1)
        self.calls.write_text("")
        result = self.run_script("purge_model_cache.sh", RAY_CLUSTER_NODE_COUNT="3")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        commands = self.calls.read_text()
        self.assertNotIn(archive, commands)
        self.assertNotIn("HF_ARCHIVE", commands)
        self.assertIn("--expected-nodes\n3\n", commands)
        self.assertIn("HF_HUB_CACHE=/hf-cache/hub", commands)
        self.assertIn("--worker\n10.65.0.130\n--worker\n10.65.0.131\nnvidia/Llama-3.1-8B-Instruct-NVFP4", commands)

        self.calls.write_text("")
        result = self.run_script("purge_model_cache.sh", SINGLE_NODE_ONLY="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        commands = self.calls.read_text()
        self.assertNotIn(archive, commands)
        self.assertNotIn("HF_ARCHIVE", commands)
        self.assertIn(f"-v\n{self.env['HF_CACHE']}:/hf-cache\n", commands)
        self.assertNotIn("--worker", commands)

    def test_purge_refuses_archive_overlap_before_docker(self) -> None:
        self._configure_cache_fixture()
        archive = Path(self.env["HF_ARCHIVE"])
        alias = self.root / "alias"
        alias.symlink_to(archive)
        local_cache = Path(self.env["HF_CACHE"])
        (local_cache / "hub").symlink_to(archive / "hub")
        for cache in (archive, archive / "hub", archive.parent, alias, alias / "nested", local_cache):
            with self.subTest(cache=cache):
                result = self.run_script("purge_model_cache.sh", HF_CACHE=str(cache))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("overlaps HF_ARCHIVE", result.stderr)
                self.assertFalse(self.calls.exists())

    def test_distributed_purge_requires_safe_mount_and_idle_original_cluster(self) -> None:
        self._configure_cache_fixture()
        for overrides, diagnostic in (
            ({"MOCK_RAY_CACHE": self.env["HF_ARCHIVE"], "HF_CACHE": ""}, "overlaps HF_ARCHIVE"),
            ({"MOCK_RAY_CACHE": self.env["HF_ARCHIVE"]}, "conflicts"),
            ({"MOCK_RAY_DOWN": "1"}, "refusing head-only"),
            ({"PURGE_WORKER": "0"}, "refusing head-only"),
            ({"MOCK_BUSY": "1"}, "BUSY"),
            ({"CAMPAIGN_RAY_RUNTIME_SHA256": "0" * 64}, "Ray membership or runtime changed"),
        ):
            with self.subTest(overrides=overrides):
                self.calls.write_text("")
                result = self.run_script("purge_model_cache.sh", RAY_CLUSTER_NODE_COUNT="3", **overrides)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(diagnostic, result.stderr)
                self.assertNotIn("purge_model_cache_container.py", self.calls.read_text())
                self.assertNotIn("run", self.calls.read_text().splitlines())

    def test_purge_wrapper_passes_explicit_cache_pruning_opt_out(
        self: ConnectXPreflightTests,
    ) -> None:
        self._configure_cache_fixture()
        result = self.run_script(
            "purge_model_cache.sh",
            MODEL_LABELS="llama3.1-8b",
            MODELS_YAML=str(ROOT / "configs" / "default" / "models.yaml"),
            PURGE_CACHE_GARBAGE="0",
            PURGE_WORKER="0",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        arguments = self.calls.read_text().splitlines()
        self.assertIn("--no-prune-cache-garbage", arguments)

    def test_purge_wrapper_prunes_cache_garbage_by_default(
        self: ConnectXPreflightTests,
    ) -> None:
        self._configure_cache_fixture()
        result = self.run_script(
            "purge_model_cache.sh",
            MODEL_LABELS="",
            MODELS_YAML=str(ROOT / "configs" / "default" / "models.yaml"),
            PURGE_CACHE_GARBAGE="",
            PURGE_WORKER="0",
            DRY_RUN="1",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        arguments = self.calls.read_text().splitlines()
        self.assertIn("--dry-run", arguments)
        self.assertNotIn("--no-prune-cache-garbage", arguments)

    def test_compile_cleanup_retains_weights_and_disables_pruning(
        self: ConnectXPreflightTests,
    ) -> None:
        self._configure_cache_fixture()
        result = self.run_script(
            "purge_model_cache.sh",
            MODEL_LABELS="llama3.1-8b",
            MODELS_YAML=str(ROOT / "configs" / "default" / "models.yaml"),
            PURGE_WEIGHTS="0", PURGE_COMPILE_CACHE="1",
            PURGE_CACHE_GARBAGE="1", PURGE_WORKER="0",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        arguments = self.calls.read_text().splitlines()
        self.assertIn("--compile-cache", arguments)
        self.assertIn("--no-prune-cache-garbage", arguments)
        self.assertNotIn("meta-llama/Llama-3.1-8B-Instruct", arguments)

    def test_socket_tuning_is_forwarded_to_ray_container(
        self: ConnectXPreflightTests,
    ) -> None:
        self.command("docker", '''case "$*" in
          'info --format '*) echo '{"server_version":"test-version","storage_driver":"test-store"}';;
          'image inspect '*) printf '%s' "$MOCK_IMAGE_INSPECT";;
          'inspect '*) echo true;;
          *'ray status'*) echo 'Active:';;
          'run '*) printf '%s\\n' "$@" > "$CALL_LOG";; esac''')
        image_id = "sha256:" + "a" * 64
        layer_id = "sha256:" + "b" * 64
        image_inspect = (
            f'{{"Id":"{image_id}","Os":"linux","Architecture":"arm64",'
            f'"RootFS":{{"Type":"layers","Layers":["{layer_id}"]}},"Config":{{}}}}'
        )
        result = self.run_script("start_ray.sh", "head", NCCL_IB_DISABLE="1",
                                 NCCL_NSOCKS_PERTHREAD="4", NCCL_SOCKET_NTHREADS="4",
                                 VLLM_IMAGE=image_id, MOCK_IMAGE_INSPECT=image_inspect)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = self.calls.read_text().splitlines()
        self.assertIn("NCCL_NSOCKS_PERTHREAD=4", args)
        self.assertIn("NCCL_SOCKET_NTHREADS=4", args)
        self.assertIn("BENCH_RAY_ROLE=head", args)
        self.assertIn(f"{self.env['HF_CACHE']}:/hf-cache", args)
        self.assertIn(f"BENCH_VLLM_IMAGE={image_id}", args)
        self.assertRegex("\n".join(args), r"BENCH_VLLM_IMAGE_RUNTIME_DIGEST=sha256:[0-9a-f]{64}\n")
        host_platform_argument = next(value for value in args if value.startswith("BENCH_HOST_PLATFORM="))
        host_platform = json.loads(host_platform_argument.split("=", 1)[1])
        self.assertEqual(host_platform["docker"], {
            "server_version": "test-version", "storage_driver": "test-store",
        })
        self.assertIn("firmware", host_platform)

        self.command("python3", '''if [[ "${1:-}" == - && "${2:-}" == "$HOST_SCRIPT_DIR" ]]; then
          exit 1
        fi
        exec "$REAL_PYTHON" "$@"''')
        result = self.run_script(
            "start_ray.sh", "head", NCCL_IB_DISABLE="1", VLLM_IMAGE=image_id,
            MOCK_IMAGE_INSPECT=image_inspect, HOST_SCRIPT_DIR=str(ROOT / "scripts"),
            REAL_PYTHON=sys.executable,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("WARNING: host platform inventory unavailable; continuing", result.stderr)
        args = self.calls.read_text().splitlines()
        self.assertFalse(any(value.startswith("BENCH_HOST_PLATFORM=") for value in args))

    def test_separate_heads_have_independent_join_addresses(self) -> None:
        self.command("ip", """
          case "$*" in
            '-4 route get 192.0.2.10') echo '192.0.2.10 dev cx0 src 192.0.2.11';;
            '-4 route get 192.0.2.20') echo '192.0.2.20 dev cx0 src 192.0.2.21';;
            *) exit 1;;
          esac
        """)
        self.command("docker", """
          case "$*" in
            'ps --format '*) exit 0;;
            'inspect '*) echo true;;
            *'ray status'*) echo 'Active:';;
            *'/tmp/cache_access_probe.py'*) exit 0;;
            'run '*) printf '%s\n' "$@" > "$CALL_LOG";;
          esac
        """)
        for address, local_address in (("192.0.2.10", "192.0.2.11"),
                                       ("192.0.2.20", "192.0.2.21")):
            result = self.run_script(
                "start_ray.sh", "worker", f"{address}:6379",
                CX_IFACE="", NCCL_IB_DISABLE="1",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            arguments = self.calls.read_text().splitlines()
            self.assertIn(f"--address={address}:6379", arguments)
            self.assertIn(f"VLLM_HOST_IP={local_address}", arguments)

    def test_interconnect_identity_is_bound_to_requested_policy(self) -> None:
        self.command("docker", """
          if [[ "$*" == *'python3 - '* ]]; then
            echo '[{"node_ip":"192.0.2.1"},{"node_ip":"192.0.2.2"}]'
          else
            exit 99
          fi
        """)
        env = {"CAMPAIGN_LOCK_FILE": str(self.root / "campaign.lock")}
        rdma = self.run_script("interconnect_extra_bench.sh", "--fingerprint-only", **env)
        tcp = self.run_script("interconnect_extra_bench.sh", "--fingerprint-only", NCCL_IB_DISABLE="1", **env)
        self.assertEqual(rdma.returncode, 0, rdma.stderr)
        self.assertEqual(tcp.returncode, 0, tcp.stderr)
        self.assertRegex(rdma.stdout.strip(), r"^[0-9a-f]{64}$")
        self.assertNotEqual(rdma.stdout, tcp.stdout)

    def test_allreduce_identity_matches_offline_validator_without_latency_gate(self) -> None:
        import hashlib
        from scripts import validate_campaign as validator

        membership = json.dumps([{"node_ip": "192.0.2.1"}, {"node_ip": "192.0.2.2"}])
        self.command("docker", 'printf "%s\\n" "$MOCK_MEMBERSHIP"')
        policy_environment = {
            "ALLREDUCE_PORT": "29517", "ALLREDUCE_MIN_1G_BUSBW_GBPS": "16",
            "ALLREDUCE_MAX_8B_LATENCY_S": "nan",
        }
        result = self.run_script(
            "ray_allreduce_bench.sh", "--fingerprint-only", MOCK_MEMBERSHIP=membership,
            CAMPAIGN_LOCK_FILE=str(self.root / "campaign.lock"), **policy_environment,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with mock.patch.dict(os.environ, policy_environment):
            expected_fingerprint = validator._expected_allreduce_fingerprint(
                hashlib.sha256(membership.encode()).hexdigest(),
                {"schema": "serving-v4", "nccl_ib_disable": "0"},
            )
        self.assertEqual(result.stdout.strip(), expected_fingerprint)

    def test_microbench_wrappers_select_groups_and_sweep_pairs(self) -> None:
        from json import dumps

        node_ips = tuple(f"192.0.2.{number}" for number in range(1, 5))
        membership = dumps([{"node_ip": address} for address in node_ips])
        self.command("docker", '''
          case "$*" in
            'ps --format '*) exit 0;;
            'inspect -f '*) echo true;;
            *'python3 - --mode '*) echo '[resources] worker is idle';;
            *'python3 - '*) printf '%s\\n' "$MOCK_MEMBERSHIP";;
            *'python3 -u - '*)
              while [[ "$1" != -u ]]; do shift; done
              shift 2
              printf '%s\\n' "$*" >> "$CALL_LOG"
              echo 'synthetic NCCL log' >&2
              if [[ "$1" != *' '* && "$1" != --require-full-cluster ]]; then
                printf 'collective,transport,bytes,avg_s,min_s,algbw_GBps,busbw_GBps\\n'
                for collective in allreduce sendrecv; do
                  for exponent in 20 25 28 30 32 33 34 35; do
                    printf '%s,roce,%s,0.001,0.001,1,1\\n' "$collective" "$((1 << exponent))"
                  done
                done
              else
                echo 'bytes,avg_s,min_s,algbw_GBps,busbw_GBps'
                for exponent in 20 25 28 30 32 33 34 35; do
                  printf '%s,0.001,0.001,1,1\\n' "$((1 << exponent))"
                done
              fi;;
            *) exit 99;;
          esac
        ''')
        environment = {
            "MOCK_MEMBERSHIP": membership,
            "OUT_DIR": str(self.root / "microbench"),
            "CAMPAIGN_LOCK_FILE": str(self.root / "campaign.lock"),
        }
        for selection, prefix in (
            (("all",), "allreduce_ray"),
            (node_ips[1:][::-1], "allreduce_subset"),
            (node_ips[2:], "allreduce_subset"),
        ):
            with self.subTest(selection=selection):
                result = self.run_script("ray_allreduce_bench.sh", "--nodes", *selection, **environment)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                call = self.calls.read_text().splitlines()[-1]
                if selection == ("all",):
                    self.assertEqual(call.split()[:5], ["--require-full-cluster", *node_ips])
                else:
                    self.assertEqual(call.split()[:len(selection)], sorted(selection))
                self.assertIn(f"{prefix}_", result.stdout)

        self.calls.write_text("")
        result = self.run_script("interconnect_extra_bench.sh", "--nodes", "all", **environment)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        pairs = {
            (first, second)
            for index, first in enumerate(node_ips)
            for second in node_ips[index + 1:]
        }
        calls = self.calls.read_text().splitlines()
        self.assertCountEqual(calls, [f"{first} {second} 29518" for first, second in pairs])
        results_dir = Path(environment["OUT_DIR"]) / "results" / "pairs"
        self.assertCountEqual(
            [path.parent.name for path in results_dir.glob("*/*.csv")],
            [f"{first}--{second}" for first, second in pairs],
        )
        for selection in ((node_ips[0], node_ips[0]), (node_ips[0], "192.0.2.99"), (node_ips[0],)):
            with self.subTest(invalid_selection=selection):
                result = self.run_script("interconnect_extra_bench.sh", "--nodes", *selection, **environment)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(self.calls.read_text().splitlines(), calls)

    def test_microbench_wrappers_repeat_custom_sweeps(self) -> None:
        self.command("docker", '''
          case "$*" in
            *'ps --format '*) exit 0;;
            *'inspect -f '*) echo true;;
            *'python3 - --mode '*) echo '[resources] worker is idle';;
            *'python3 - '*) echo '[{"node_ip":"192.0.2.1"},{"node_ip":"192.0.2.2"}]';;
            *'python3 -u - '*)
              [[ "${@: -1}" == "4096 32" ]] || exit 99
              if [[ "$*" == *--require-full-cluster* ]]; then
                echo 'bytes,avg_s,min_s,algbw_GBps,busbw_GBps'
                printf '%s,0.001,0.001,1,1\n' 4096 32
              else
                echo 'collective,transport,bytes,avg_s,min_s,algbw_GBps,busbw_GBps'
                for collective in allreduce sendrecv; do
                  for size in 4096 32; do
                    printf '%s,roce,%s,0.001,0.001,1,1\n' "$collective" "$size"
                  done
                done
              fi;;
            *) exit 99;;
          esac
        ''')
        for script, expected_sizes in (
            ("ray_allreduce_bench.sh", [4096, 32]),
            ("interconnect_extra_bench.sh", [4096, 32, 4096, 32]),
        ):
            with self.subTest(script=script):
                out = self.root / script
                result = self.run_script(
                    script, "--sizes", "4KiB", "32", "--repeats", "2",
                    CAMPAIGN_LOCK_FILE=str(self.root / "campaign.lock"), OUT_DIR=str(out),
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                results = sorted((out / "results").glob("*.csv"))
                self.assertEqual(len(results), 2)
                for repeat, path in enumerate(results, start=1):
                    self.assertTrue(path.stem.endswith(f"-r{repeat}of2"))
                    with path.open(newline="") as handle:
                        self.assertEqual([int(row["bytes"]) for row in csv.DictReader(handle)], expected_sizes)

    def test_failed_microbench_keeps_diagnostics_without_publishing_csv(self):
        self.command("docker", '''case "$*" in
          *'ps --format '*) exit 0;;
          *'inspect -f '*) echo true;;
          *'python3 - --mode '*) echo '[resources] worker is idle';;
          *'python3 - '*) echo '[{"node_ip":"192.0.2.1"},{"node_ip":"192.0.2.2"}]';;
          *'python3 -u - '*) echo 'Ray startup diagnostic'
            echo 'NCCL failure diagnostic' >&2
            exit 3;;
          *) exit 99;; esac''')
        for script in ("ray_allreduce_bench.sh", "interconnect_extra_bench.sh"):
            out = self.root / script
            result = self.run_script(script, CLUSTER_RUNTIME_FINGERPRINT="a" * 64,
                                     CAMPAIGN_LOCK_FILE=str(self.root / "campaign.lock"),
                                     OUT_DIR=str(out))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list((out / "results").glob("*.csv")), [])
            raw_logs = list((out / "logs").glob("*_raw.log"))
            self.assertEqual(len(raw_logs), 1, result.stdout + result.stderr)
            (raw,) = raw_logs
            self.assertIn("Ray startup diagnostic", raw.read_text())
            diagnostic_logs = list((out / "logs").glob("*_nccl.log"))
            self.assertEqual(len(diagnostic_logs), 1, result.stdout + result.stderr)
            (diag,) = diagnostic_logs
            self.assertIn("NCCL failure diagnostic", diag.read_text())


if __name__ == "__main__":
    unittest.main()
