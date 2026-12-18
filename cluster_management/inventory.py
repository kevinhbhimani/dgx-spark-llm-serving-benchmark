"""Validate the operator inventory and render the selected Ansible inventory."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import socket
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TypeGuard

DEFAULT_CONFIG = Path("~/.config/dgx-cluster/cluster.toml")
DEFAULT_SHARED_ROOT = "/opt/shared/llm-benchmarking"
NODE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOSTNAME = re.compile(rf"{HOST_LABEL}(?:\.{HOST_LABEL})*\.?")
SSH_TARGET = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:@[A-Za-z0-9_][A-Za-z0-9_.-]*)?")
CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]+")
HOST_SETTINGS = frozenset({
    "HF_CACHE", "CX_IFACE", "NCCL_SOCKET_IFNAME", "GLOO_SOCKET_IFNAME", "NCCL_IB_DISABLE",
    "NCCL_IB_HCA", "NCCL_IB_GID_INDEX", "NCCL_NET_PLUGIN",
})
NODE_SETTINGS = frozenset({"source_dir", "python", "container", "env"})
RESERVED_NAMES = frozenset({"all", "ungrouped", "localhost", "cluster_nodes"})
PYTHON_EXEC = (
    "import base64, os, sys; path = os.path.expanduser(os.fsdecode(base64.b64decode(sys.argv[1]))); "
    "os.execv(path, [path, *sys.argv[2:]])"
)


class InventoryError(ValueError):
    """An invalid configuration or node selection."""


@dataclass(frozen=True)
class Controller:
    node: str
    ssh_target: str
    shared_root: str
    results_root: str


@dataclass(frozen=True)
class Node:
    hostname: str
    ssh_target: str | None
    ray_ip: str
    source_dir: str
    python: str
    container: str
    env: dict[str, str]


@dataclass(frozen=True)
class Profile:
    head: str
    nodes: tuple[str, ...]
    ray_port: int


@dataclass(frozen=True)
class Inventory:
    controller: Controller
    nodes: dict[str, Node]
    profiles: dict[str, Profile]
    default_profile: str
    forks: int
    install_batch: int
    digest: str

    def require_management_head(self) -> None:
        expected = short_hostname(self.nodes[self.controller.node].hostname)
        actual = short_hostname(socket.gethostname())
        if expected != actual:
            raise InventoryError(f"Run this command on management head {expected!r}, current host is {actual!r}")

    def select(
        self, profile_name: str | None, requested: list[str] | None,
    ) -> tuple[str, Profile, tuple[str, ...]]:
        name = profile_name if profile_name is not None else self.default_profile
        if name not in self.profiles:
            raise InventoryError(f"Unknown profile {name!r}")
        profile = self.profiles[name]
        if requested is None:
            return name, profile, profile.nodes
        if len(set(requested)) != len(requested):
            raise InventoryError("--nodes contains duplicate IDs")
        unknown = set(requested).difference(profile.nodes)
        if unknown:
            raise InventoryError(f"Nodes outside profile {name!r}: {', '.join(sorted(unknown))}")
        return name, profile, tuple(node for node in profile.nodes if node in requested)

    def ansible_inventory(self, profile: Profile) -> dict[str, object]:
        hosts: dict[str, dict[str, object]] = {}
        for node_id in profile.nodes:
            node = self.nodes[node_id]
            is_controller = node_id == self.controller.node
            hosts[node_id] = {
                "ansible_connection": "local" if is_controller else "ssh",
                "ansible_host": "localhost" if is_controller else node.ssh_target,
                "ansible_python_interpreter": "auto_silent",
                "cluster_hostname": node.hostname,
                "cluster_python_argv": (
                    ["/usr/bin/python3", "-c", PYTHON_EXEC, base64.b64encode(node.python.encode()).decode("ascii")]
                    if node.python.startswith("~") or any(marker in node.python for marker in ("{{", "{%", "{#"))
                    else [node.python]
                ),
            }
        return {"cluster_nodes": {"hosts": hosts}}


def short_hostname(hostname: str) -> str:
    return hostname.split(".", 1)[0].lower()


def is_table(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def is_string_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def table(value: object, name: str, allowed: frozenset[str] | None = None) -> dict[str, object]:
    if not is_table(value):
        raise InventoryError(f"{name} must be a TOML table")
    if allowed is not None and (unknown := value.keys() - allowed):
        raise InventoryError(f"{name} has unknown fields: {', '.join(sorted(unknown))}")
    return value


def literal(value: object, name: str) -> str:
    if not isinstance(value, str) or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise InventoryError(f"{name} must be a string without control characters")
    return value


def matching(value: object, pattern: re.Pattern[str], name: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise InventoryError(f"Invalid {name}: {value!r}")
    return value


def node_id(value: object, name: str) -> str:
    identifier = matching(value, NODE_ID, name)
    if identifier.lower() in RESERVED_NAMES:
        raise InventoryError(f"Reserved {name}: {identifier!r}")
    return identifier


def host_path(value: object, name: str) -> str:
    path = literal(value, name)
    if (
        not (path.startswith(("/", "~/")) or path == "~")
        or path.startswith("//")
        or ".." in PurePosixPath(path).parts
    ):
        raise InventoryError(f"{name} must be an absolute or home-relative path without '..'")
    return path


def positive_integer(value: object, name: str, maximum: int | None = None) -> int:
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        constraint = f"an integer from 1 to {maximum}" if maximum is not None else "a positive integer"
        raise InventoryError(f"{name} must be {constraint}")
    return value


def read_settings(value: object, name: str) -> dict[str, str]:
    return {
        key: host_path(setting, f"{name}.{key}") if key == "HF_CACHE" else literal(setting, f"{name}.{key}")
        for key, setting in table(value, name, HOST_SETTINGS).items()
    }


def read_nodes(values: dict[str, object], defaults: dict[str, object], controller: Controller) -> dict[str, Node]:
    nodes: dict[str, Node] = {}
    hostnames: set[str] = set()
    addresses: set[str] = set()
    environment = read_settings(defaults.get("env", {}), "defaults.env")
    source_dir = host_path(defaults.get("source_dir", "~/dgx-spark-llm-serving-benchmark"), "defaults.source_dir")
    python = host_path(defaults.get("python", "/usr/bin/python3"), "defaults.python")
    container = matching(defaults.get("container", "vllm-spark"), CONTAINER_NAME, "defaults.container")
    for identifier, entry in values.items():
        name = f"nodes.{identifier}"
        node_id(identifier, "node ID")
        fields = table(entry, name, NODE_SETTINGS | {"hostname", "ssh_target", "ray_ip"})
        hostname = matching(fields.get("hostname"), HOSTNAME, f"{name}.hostname")
        if len(hostname.rstrip(".")) > 253 or short_hostname(hostname) in hostnames:
            raise InventoryError(f"Invalid or duplicate normalized hostname {hostname!r}")
        target = None
        if "ssh_target" in fields or identifier != controller.node:
            target = matching(fields.get("ssh_target"), SSH_TARGET, f"{name}.ssh_target")
        address_value = literal(fields.get("ray_ip"), f"{name}.ray_ip")
        try:
            address = ipaddress.IPv4Address(address_value)
        except ipaddress.AddressValueError as error:
            raise InventoryError(f"{name}.ray_ip must be an IPv4 address") from error
        if (
            str(address) in addresses or address.is_unspecified or address.is_multicast
            or address == ipaddress.IPv4Address("255.255.255.255")
        ):
            raise InventoryError(f"Invalid or duplicate Ray IPv4 address {address}")
        hostnames.add(short_hostname(hostname))
        addresses.add(str(address))
        nodes[identifier] = Node(
            hostname, target, str(address),
            host_path(fields.get("source_dir", source_dir), f"{name}.source_dir"),
            host_path(fields.get("python", python), f"{name}.python"),
            matching(fields.get("container", container), CONTAINER_NAME, f"{name}.container"),
            environment | read_settings(fields.get("env", {}), f"{name}.env"),
        )
    if controller.node not in nodes:
        raise InventoryError(f"controller.node refers to an unknown node {controller.node!r}")
    return nodes


def read_profiles(
    values: dict[str, object], nodes: dict[str, Node], default_port: int,
) -> dict[str, Profile]:
    profiles: dict[str, Profile] = {}
    for identifier, entry in values.items():
        matching(identifier, NODE_ID, "profile name")
        name = f"profiles.{identifier}"
        fields = table(entry, name, frozenset({"head", "nodes", "ray_port"}))
        head = node_id(fields.get("head"), f"{name}.head")
        members = fields.get("nodes")
        if (
            not is_string_list(members) or not members or len(set(members)) != len(members)
            or set(members).difference(nodes) or head not in members
        ):
            raise InventoryError(f"{name}.nodes must contain unique known node IDs including {head!r}")
        profiles[identifier] = Profile(
            head, tuple(members), positive_integer(fields.get("ray_port", default_port), f"{name}.ray_port", 65535),
        )
    return profiles


def load_inventory(path: Path) -> Inventory:
    try:
        contents = path.expanduser().read_bytes()
        raw = tomllib.loads(contents.decode("utf-8"))
    except (OSError, ValueError, RuntimeError) as error:
        raise InventoryError(f"Cannot read inventory {path}: {error}") from error
    fields = table(
        raw, "inventory", frozenset({"schema_version", "default_profile", "controller", "defaults", "nodes", "profiles"}),
    )
    if type(fields.get("schema_version")) is not int or fields.get("schema_version") != 1:
        raise InventoryError("schema_version must be 1")
    endpoint = table(
        fields.get("controller"), "controller", frozenset({"node", "ssh_target", "shared_root", "results_root"}),
    )
    shared_root = host_path(endpoint.get("shared_root", DEFAULT_SHARED_ROOT), "controller.shared_root")
    if shared_root.rstrip("/") in {"/opt/shared", "/opt/shared/dgx-cluster"}:
        shared_root = DEFAULT_SHARED_ROOT
    controller = Controller(
        node_id(endpoint.get("node"), "controller.node"),
        matching(endpoint.get("ssh_target"), SSH_TARGET, "controller.ssh_target"),
        shared_root,
        host_path(endpoint.get("results_root"), "controller.results_root"),
    )
    defaults = table(
        fields.get("defaults", {}), "defaults", NODE_SETTINGS | {"ray_port", "forks", "install_batch"},
    )
    nodes = read_nodes(table(fields.get("nodes"), "nodes"), defaults, controller)
    profiles = read_profiles(
        table(fields.get("profiles"), "profiles"), nodes,
        positive_integer(defaults.get("ray_port", 6379), "defaults.ray_port", 65535),
    )
    default_profile = matching(fields.get("default_profile"), NODE_ID, "default_profile")
    if default_profile not in profiles:
        raise InventoryError(f"default_profile refers to an unknown profile {default_profile!r}")
    return Inventory(
        controller, nodes, profiles, default_profile,
        positive_integer(defaults.get("forks", 4), "defaults.forks"),
        positive_integer(defaults.get("install_batch", 1), "defaults.install_batch"),
        hashlib.sha256(contents).hexdigest(),
    )
