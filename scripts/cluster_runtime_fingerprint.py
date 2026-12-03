#!/usr/bin/env python3
"""Emit canonical runtime facts for the GPU nodes discovered by Ray."""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import platform
import re
import subprocess
import sys
from typing import Literal, TypeAlias

import ray


JsonValue: TypeAlias = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]
EXPECTED_ARGUMENT_COUNT = 5
LOCAL_IMAGE_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
SETUP_DIFFERENCE_PREFIX = "[cluster-setup-difference] "
RUNTIME_ENV_NAMES = (
    "NCCL_SOCKET_IFNAME",
    "GLOO_SOCKET_IFNAME",
    "NCCL_IB_DISABLE",
    "NCCL_DEBUG",
    "NCCL_DEBUG_SUBSYS",
    "NCCL_IB_HCA",
    "NCCL_NET_PLUGIN",
    "NCCL_IB_GID_INDEX",
    "NCCL_NSOCKS_PERTHREAD",
    "NCCL_SOCKET_NTHREADS",
    "TORCHINDUCTOR_AUTOGRAD_CACHE",
    "HF_HUB_OFFLINE",
    "TRANSFORMERS_OFFLINE",
)
SHARED_RUNTIME_ENV_NAMES = (
    "NCCL_IB_DISABLE",
    "NCCL_DEBUG",
    "NCCL_DEBUG_SUBSYS",
    "NCCL_NET_PLUGIN",
    "NCCL_NSOCKS_PERTHREAD",
    "NCCL_SOCKET_NTHREADS",
    "TORCHINDUCTOR_AUTOGRAD_CACHE",
    "HF_HUB_OFFLINE",
    "TRANSFORMERS_OFFLINE",
)


def package_version(package_name: str) -> str:
    try:
        return importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return "<missing>"


def report_setup_difference(
    field: str, values_by_node: JsonObject, severity: Literal["warning", "error"], message: str
) -> None:
    print(SETUP_DIFFERENCE_PREFIX + json.dumps({
        "field": field, "values_by_node": values_by_node,
        "severity": severity, "message": message,
    }, sort_keys=True, separators=(",", ":")), file=sys.stderr)


if len(sys.argv) != EXPECTED_ARGUMENT_COUNT:
    raise SystemExit(
        "usage: cluster_runtime_fingerprint.py IMAGE RAY_VERSION NCCL_IB_DISABLE NODE_COUNT"
    )
expected_image, expected_ray, expected_transport, node_count = sys.argv[1:]
ray.init(address="auto", log_to_driver=False)


@ray.remote(num_cpus=0, num_gpus=0)
def facts(expected_ip: str, expected_node_id: str) -> JsonObject:
    import torch

    node_ip = ray.util.get_node_ip_address()
    node_id = ray.get_runtime_context().get_node_id()
    if (node_ip, node_id) != (expected_ip, expected_node_id):
        raise RuntimeError(f"runtime probe landed on unexpected Ray node {node_ip} ({node_id})")
    gpu_query = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=name,driver_version,power.limit,compute_cap,"
            "clocks.max.graphics,clocks.applications.graphics,"
            "clocks.default_applications.graphics",
            "--format=csv,noheader,nounits",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip().splitlines()
    if len(gpu_query) != 1:
        raise RuntimeError(
            f"expected one GPU, nvidia-smi returned {len(gpu_query)}"
        )
    (
        gpu_name,
        driver,
        power_limit,
        compute_capability,
        max_graphics_clock,
        application_graphics_clock,
        default_application_graphics_clock,
    ) = (part.strip() for part in gpu_query[0].split(","))
    installed_packages = sorted(
        line.strip()
        for line in subprocess.run(
            [sys.executable, "-m", "pip", "freeze", "--all"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.splitlines()
        if line.strip()
    )
    runtime_environment: dict[str, str] = {
        name: os.environ.get(name, "") for name in RUNTIME_ENV_NAMES
    }
    shared_runtime_environment: dict[str, str] = {
        name: runtime_environment[name] for name in SHARED_RUNTIME_ENV_NAMES
    }
    host_platform: JsonValue = None
    try:
        host_platform = json.loads(os.environ.get("BENCH_HOST_PLATFORM", "null"))
    except ValueError:
        pass
    if not isinstance(host_platform, dict) or not host_platform:
        host_platform = None
    row: JsonObject = {
        "node_id": node_id,
        "node_ip": node_ip,
        "hostname": os.environ.get("BENCH_HOSTNAME", platform.node()),
        "runtime_env": runtime_environment,
        "shared_runtime_env": shared_runtime_environment,
        "declared_image": os.environ.get("BENCH_VLLM_IMAGE", ""),
        "declared_ray": os.environ.get("BENCH_RAY_VERSION", ""),
        "python": platform.python_version(),
        "ray": package_version("ray"),
        "vllm": package_version("vllm"),
        "torch": package_version("torch"),
        "cuda_runtime": str(torch.version.cuda),
        "pip_freeze": installed_packages,
        "pip_freeze_sha256": hashlib.sha256(
            "\n".join(installed_packages).encode()
        ).hexdigest(),
        "gpu_name": gpu_name,
        "compute_capability": compute_capability,
        "driver": driver,
        "power_limit_w": power_limit,
        "max_graphics_clock_mhz": max_graphics_clock,
        "application_graphics_clock_mhz": application_graphics_clock,
        "default_application_graphics_clock_mhz": default_application_graphics_clock,
        "host_platform": host_platform,
    }
    image_runtime_digest = os.environ.get("BENCH_VLLM_IMAGE_RUNTIME_DIGEST")
    if image_runtime_digest:
        row["image_runtime_digest"] = image_runtime_digest
    return row


gpu_nodes = [
    node for node in ray.nodes()
    if node.get("Alive") and node.get("Resources", {}).get("GPU", 0) > 0
]
head_nodes = [
    node for node in gpu_nodes
    if "node:__internal_head__" in node["Resources"]
]
if len(head_nodes) != 1 or head_nodes[0]["NodeManagerAddress"] != ray.util.get_node_ip_address():
    raise SystemExit("run the benchmark on the Ray head with one GPU")
head_node = head_nodes[0]
if any(node["Resources"]["GPU"] != 1 for node in gpu_nodes):
    raise SystemExit("each DGX Spark Ray GPU node must advertise one GPU")
if len({node["NodeManagerAddress"] for node in gpu_nodes}) != len(gpu_nodes):
    raise SystemExit("Ray GPU nodes must have distinct IP addresses")
if int(node_count) and len(gpu_nodes) != int(node_count):
    raise SystemExit(f"requested {node_count} Ray GPU nodes, found {len(gpu_nodes)}")

ordered_nodes = [head_node, *sorted(
    (node for node in gpu_nodes if node != head_node),
    key=lambda node: node["NodeManagerAddress"],
)]
references = [
    facts.options(resources={f"node:{node['NodeManagerAddress']}": 0.001}).remote(
        node["NodeManagerAddress"], node["NodeID"]
    )
    for node in ordered_nodes
]
try:
    rows: list[JsonObject] = ray.get(references, timeout=90)
except ray.exceptions.GetTimeoutError:
    for reference in references:
        ray.cancel(reference, force=True)
    raise SystemExit("timed out after 90s collecting pinned per-node runtime facts")
except Exception as error:
    for reference in references:
        ray.cancel(reference, force=True)
    raise SystemExit(
        f"cluster runtime probe failed: {type(error).__name__}: {error}"
    ) from error

platform_node_facts = (
    "host_platform",
    "runtime_env",
    "gpu_name",
    "compute_capability",
    "driver",
    "power_limit_w",
    "max_graphics_clock_mhz",
    "application_graphics_clock_mhz",
    "default_application_graphics_clock_mhz",
)
for key in platform_node_facts:
    values_by_node: JsonObject = {str(row["node_ip"]): row[key] for row in rows}
    values = {
        json.dumps(value, sort_keys=True, separators=(",", ":"))
        for value in values_by_node.values()
    }
    if len(values) != 1 or (key == "host_platform" and None in values_by_node.values()):
        report_setup_difference(
            key, values_by_node, "warning",
            f"cluster platform difference or unavailable inventory for {key}:",
        )

head_image_runtime_digest = rows[0].get("image_runtime_digest")
can_compare_image_contents = (
    LOCAL_IMAGE_ID_PATTERN.fullmatch(expected_image) is not None
    and isinstance(head_image_runtime_digest, str)
    and LOCAL_IMAGE_ID_PATTERN.fullmatch(head_image_runtime_digest) is not None
)
blocking_differences: list[str] = []
for index, row in enumerate(rows):
    environment = row["runtime_env"]
    if not isinstance(environment, dict) or environment["NCCL_IB_DISABLE"] != expected_transport:
        message = f"node {row['node_ip']} has unexpected NCCL_IB_DISABLE"
        blocking_differences.append(message)
        report_setup_difference("runtime_env", {str(row["node_ip"]): environment}, "error", message)
    if not isinstance(environment, dict) or any(
        environment.get(name) != "1" for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
    ):
        message = f"node {row['node_ip']} needs offline Hugging Face settings; restart Ray with scripts/start_ray.sh"
        blocking_differences.append(message)
        report_setup_difference("runtime_env", {str(row["node_ip"]): environment}, "error", message)
    declared_image = row["declared_image"]
    has_matching_image_runtime = (
        index > 0 and can_compare_image_contents
        and isinstance(declared_image, str) and LOCAL_IMAGE_ID_PATTERN.fullmatch(declared_image) is not None
        and row.get("image_runtime_digest") == head_image_runtime_digest
    )
    if declared_image != expected_image and not has_matching_image_runtime:
        message = (
            f"node {row['node_ip']} image mismatch: {declared_image!r} != {expected_image!r}. "
            "Different local IDs require matching image contents recorded at Ray startup."
        )
        blocking_differences.append(message)
        report_setup_difference("declared_image", {str(row["node_ip"]): {
            "declared": declared_image, "expected": expected_image,
            "image_runtime_digest": row.get("image_runtime_digest"),
            "head_image_runtime_digest": head_image_runtime_digest,
        }}, "error", message)
    elif declared_image != expected_image:
        report_setup_difference("declared_image", {str(row["node_ip"]): {
            "declared": declared_image, "expected": expected_image,
            "image_runtime_digest": row.get("image_runtime_digest"),
        }}, "warning", "different local image IDs with verified matching contents")
    if row["declared_ray"] != expected_ray or row["ray"] != expected_ray:
        message = (
            f"node {row['node_ip']} Ray mismatch: declared={row['declared_ray']!r}, "
            f"installed={row['ray']!r}, expected={expected_ray!r}"
        )
        blocking_differences.append(message)
        report_setup_difference("ray", {str(row["node_ip"]): {
            "declared": row["declared_ray"], "installed": row["ray"], "expected": expected_ray,
        }}, "error", message)

shared_node_facts = (
    "python",
    "ray",
    "vllm",
    "torch",
    "cuda_runtime",
    "pip_freeze_sha256",
    "shared_runtime_env",
)
for key in shared_node_facts:
    values = {
        json.dumps(row[key], sort_keys=True, separators=(",", ":")) for row in rows
    }
    if len(values) != 1:
        message = f"cluster runtime mismatch for {key}: {sorted(values)}"
        blocking_differences.append(message)
        values_by_node = {str(row["node_ip"]): row[key] for row in rows}
        if key == "pip_freeze_sha256":
            values_by_node = {str(row["node_ip"]): {
                "sha256": row[key], "pip_freeze": row["pip_freeze"],
            } for row in rows}
        report_setup_difference(key, values_by_node, "error", message)

if blocking_differences:
    raise SystemExit("\n".join(blocking_differences))

print(json.dumps(rows, sort_keys=True, separators=(",", ":")))
