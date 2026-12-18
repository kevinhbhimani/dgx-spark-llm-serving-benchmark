"""Node-local probes and actions for the cluster lifecycle playbook."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

ENVIRONMENT_KEYS = (
    "HF_CACHE", "CX_IFACE", "NCCL_SOCKET_IFNAME", "GLOO_SOCKET_IFNAME",
    "NCCL_IB_DISABLE", "NCCL_IB_HCA", "NCCL_IB_GID_INDEX", "NCCL_NET_PLUGIN",
)
CONTAINER_ID = re.compile(r"[a-f0-9]{64}")
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
CONTAINER_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
OWNERSHIP_LABEL = "org.dgx-spark.benchmark.ray"
SETTINGS_FILE = ".env.cluster"
LOADER = "scripts/load_env.sh"
RECEIPT_FILE = ".offline-release.json"
CURRENT_RUNTIME = "cluster_runtime"
COMPATIBILITY_KEYS = (
    "platform", "ray_version", "image_inputs", "python_implementation",
    "python_version", "client_lock_sha256",
)
EFFECTIVE_KEYS = (*ENVIRONMENT_KEYS, "CAMPAIGN_LOCK_FILE", "VLLM_IMAGE", "RAY_VERSION", "SINGLE_NODE_ONLY")
CONTAINER_ENV_KEYS = tuple(key for key in ENVIRONMENT_KEYS if key not in {"HF_CACHE", "CX_IFACE"})
COMMAND_TIMEOUT = 30
SOURCE_CHECK_CODE = """
from pathlib import Path
import sys

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "offline"))
from source_release import RECEIPT_FILENAME, TRANSACTION_FILENAME, Release, SourceFile

if (root / TRANSACTION_FILENAME).exists():
    sys.exit("a source transaction is interrupted, retry the release operation")
receipt = Release.read(root / RECEIPT_FILENAME)
for entry in receipt.files:
    if SourceFile.inspect(root, entry.path) != entry:
        sys.exit(f"managed path differs from the registered source: {entry.path}")
print(receipt.source_sha256)
"""
CLIENT_CHECK_CODE = """
import json
import platform
import sys
from contextlib import redirect_stdout

sys.path.insert(0, sys.argv[1])
from check_environment import main, installed_distributions, _json_sha256

with redirect_stdout(sys.stderr):
    if main([]):
        sys.exit(1)
print(json.dumps([
    platform.python_implementation(), f"{sys.version_info.major}.{sys.version_info.minor}",
    _json_sha256(installed_distributions()),
]))
"""
MEMBERSHIP_CODE = """
import json
import ray
import sys

ray.init(address=sys.argv[1], log_to_driver=False)
nodes = [
    {
        "ip": node["NodeManagerAddress"],
        "gpus": node["Resources"].get("GPU", 0),
        "is_head": node["Resources"].get("node:__internal_head__", 0) > 0,
    }
    for node in ray.nodes()
    if node["Alive"]
]
ray.shutdown()
print(json.dumps(nodes))
"""
EFFECTIVE_ENV_CODE = """
root="$1"
_load_env_skip_cluster="$2"
shift 2
unset DGX_SPARK_ENV_LOADED
source "$root/scripts/connectx_env.sh" >/dev/null 2>&1 || exit 1
for key in "$@"; do printf '%s\\0' "${!key-}"; done
"""


@dataclass(frozen=True)
class Request:
    action: str
    source_dir: str
    hostname: str
    environment: dict[str, str]
    ray_ip: str
    ray_port: int
    head_ip: str
    role: str
    container_name: str
    expected_container_id: str = ""
    expected_members: tuple[str, ...] = ()
    allowed_members: tuple[str, ...] = ()

    @property
    def root(self) -> Path:
        return Path(self.source_dir).expanduser()

    @property
    def endpoint(self) -> str:
        return f"{self.head_ip}:{self.ray_port}"

    @property
    def overrides(self) -> dict[str, str]:
        values = {**self.environment, "RAY_NODE_IP": self.ray_ip, "VLLM_CONTAINER": self.container_name}
        if values.get("HF_CACHE"):
            values["HF_CACHE"] = str(Path(values["HF_CACHE"]).expanduser())
        return values

    def process_environment(self) -> dict[str, str]:
        return {**os.environ, **self.overrides, "RAY_PORT": str(self.ray_port)}


@dataclass(frozen=True)
class Container:
    identifier: str
    state: str
    role: str
    endpoint: str
    node_ip: str
    image_id: str
    ray_version: str
    cache: str
    environment: dict[str, str]
    is_owned: bool

    def matches_topology(self, request: Request) -> bool:
        return (self.is_owned and self.role == request.role and self.endpoint == request.endpoint
                and self.node_ip == request.ray_ip)


def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("expected a JSON object")
    return dict(value)


def string(value: object) -> str:
    return value if isinstance(value, str) else ""


def run(arguments: list[str], *, environment: dict[str, str] | None = None,
        cwd: Path | None = None, timeout: int = COMMAND_TIMEOUT,
        pass_fds: tuple[int, ...] = (), report_diagnostics: bool = False) -> str:
    result = subprocess.run(arguments, env=environment, cwd=cwd, timeout=timeout,
                            capture_output=True, text=True, pass_fds=pass_fds)
    if result.returncode:
        description = " ".join(arguments[:2]) if arguments[0] in ("docker", "ip") else arguments[0]
        detail = (result.stderr or result.stdout).strip()
        raise ValueError(f"{description} failed (exit {result.returncode}): {detail}")
    if report_diagnostics and result.stderr:
        print(result.stderr.rstrip(), file=sys.stderr)
    return result.stdout


def inspect_docker(arguments: list[str]) -> dict[str, object]:
    return mapping(json.loads(run(["docker", *arguments, "--format", "{{json .}}"])))


def inspect_container(name: str) -> Container | None:
    identifiers = run([
        "docker", "ps", "-a", "--no-trunc", "--filter", f"name=^/{re.escape(name)}$", "--format", "{{.ID}}",
    ]).splitlines()
    if not identifiers:
        return None
    if len(identifiers) != 1 or CONTAINER_ID.fullmatch(identifiers[0]) is None:
        raise ValueError(f"ambiguous Docker identity for {name}")
    identifier = identifiers[0]
    document = inspect_docker(["container", "inspect", identifier])
    if document.get("Name") != f"/{name}" or document.get("Id") != identifier:
        raise ValueError(f"container changed during inspection: {name}")
    configuration = mapping(document["Config"])
    raw_environment = configuration.get("Env")
    environment = dict(
        value.split("=", 1) for value in raw_environment if isinstance(value, str) and "=" in value
    ) if isinstance(raw_environment, list) else {}
    labels = mapping(configuration.get("Labels") or {})
    role = environment.get("BENCH_RAY_ROLE", "")
    command = configuration.get("Cmd")
    node_ip = environment.get("VLLM_HOST_IP", "")
    image_id = string(document.get("Image"))
    endpoint = ""
    if isinstance(command, list) and len(command) >= 4 and command[0] == "-lc" and command[2] == "--":
        port = string(command[-1]).removeprefix("--port=")
        if role == "head" and command[3] == "--head" and port.isascii() and port.isdecimal():
            endpoint = f"{node_ip}:{int(port)}"
        if role == "worker" and len(command) == 4 and string(command[3]).startswith("--address="):
            endpoint = string(command[3]).removeprefix("--address=")
    old_marker = (
        isinstance(command, list) and len(command) >= 4 and 'exec ray start --node-ip-address=' in string(command[1])
        and bool(environment.get("BENCH_HOSTNAME")) and bool(environment.get("BENCH_VLLM_IMAGE"))
    )
    is_owned = bool(endpoint and node_ip and environment.get("BENCH_RAY_VERSION")
                    and IMAGE_ID.fullmatch(image_id) and (labels.get(OWNERSHIP_LABEL) == "1" or old_marker))
    state = mapping(document["State"])
    status = string(state.get("Status"))
    if status not in {"created", "running", "restarting", "removing", "paused", "exited", "dead"}:
        raise ValueError(f"unknown Docker state for {name}: {status}")
    mounts = document.get("Mounts")
    cache = next((
        string(mount.get("Source")) for mount in mounts
        if isinstance(mount, dict) and mount.get("Type") == "bind" and mount.get("Destination") == "/hf-cache"
    ), "") if isinstance(mounts, list) else ""
    return Container(identifier, status, role, endpoint, node_ip, image_id,
                     environment.get("BENCH_RAY_VERSION", ""), cache, environment, is_owned)


def membership(request: Request, container: Container) -> list[str]:
    if container.state != "running" or not container.matches_topology(request) or request.role != "head":
        raise ValueError("Ray membership requires the selected profile's running head")
    output = run(["docker", "exec", container.identifier, "python3", "-B", "-c",
                  MEMBERSHIP_CODE, request.endpoint])
    nodes = json.loads(output)
    if not isinstance(nodes, list):
        raise ValueError("invalid Ray membership response")
    live: set[str] = set()
    for node in nodes:
        record = mapping(node)
        address = str(ipaddress.IPv4Address(string(record.get("ip"))))
        if address in live or type(record.get("gpus")) not in (int, float) or record["gpus"] != 1:
            raise ValueError(f"invalid Ray GPU resources or duplicate address at {address}")
        if record.get("is_head") is not (address == request.head_ip):
            raise ValueError(f"unexpected Ray head resource at {address}")
        live.add(address)
    if request.head_ip not in live:
        raise ValueError(f"Ray membership is missing head {request.head_ip}")
    return sorted(live)


def current_settings(root: Path) -> bytes | None:
    settings = root / SETTINGS_FILE
    if settings.is_symlink():
        raise ValueError(f"managed settings path is a symlink: {settings}")
    if not settings.exists():
        return None
    if not settings.is_file():
        raise ValueError(f"managed settings path is not a regular file: {settings}")
    return settings.read_bytes()


def requested_settings(request: Request) -> bytes:
    return "".join(f"{key}={shlex.quote(value)}\n" for key, value in sorted(request.overrides.items())).encode()


def supports_settings(root: Path) -> bool:
    loader = root / LOADER
    return loader.is_file() and SETTINGS_FILE in loader.read_text(encoding="utf-8")


def installed_receipt(root: Path) -> dict[str, object]:
    receipt = root / RECEIPT_FILE
    if receipt.is_symlink():
        raise ValueError(f"installed receipt is a symlink: {receipt}")
    if not receipt.exists():
        return {}
    return mapping(json.loads(receipt.read_text(encoding="utf-8")))


def check_idle(root: Path) -> None:
    run([sys.executable, "-B", str(root / "scripts/resource_manager.py"), "--mode", "all"], timeout=60)


def effective_settings(request: Request, proposed: bool, *, require_loader: bool = True) -> dict[str, str]:
    if not request.root.is_dir() or (require_loader and not supports_settings(request.root)):
        raise ValueError(f"{request.root} requires a harness update before configure or Ray startup")
    environment = request.process_environment()
    values = run(["bash", "-c", EFFECTIVE_ENV_CODE, "cluster-settings", str(request.root),
                  "1" if proposed else "0", *EFFECTIVE_KEYS], environment=environment).split("\0")
    if len(values) != len(EFFECTIVE_KEYS) + 1 or values[-1]:
        raise ValueError("cannot determine effective harness settings")
    settings = dict(zip(EFFECTIVE_KEYS, values[:-1], strict=True))
    if settings["SINGLE_NODE_ONLY"] != "0":
        raise ValueError("cluster operations require SINGLE_NODE_ONLY=0")
    return settings


def check_host_settings(request: Request, settings: dict[str, str], proposed: bool) -> None:
    addresses = run(["ip", "-4", "-o", "addr", "show"]).splitlines()
    interface_names = {fields[1] for line in addresses if len(fields := line.split()) >= 4 and fields[2] == "inet"}
    local_addresses = {fields[3].split("/")[0] for line in addresses
                       if len(fields := line.split()) >= 4 and fields[2] == "inet"}
    if request.ray_ip not in local_addresses:
        raise ValueError(f"configured Ray address {request.ray_ip} is not assigned to this host")
    for key in ("NCCL_SOCKET_IFNAME", "GLOO_SOCKET_IFNAME"):
        selectors = settings[key]
        if not selectors:
            continue
        is_exclusion_list = key == "NCCL_SOCKET_IFNAME" and selectors.startswith("^")
        for selector in selectors.removeprefix("^").split(","):
            exact = key == "GLOO_SOCKET_IFNAME" or selector.startswith("=")
            name = selector.removeprefix("=")
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                raise ValueError(f"invalid {key} interface selector: {selector}")
            if not is_exclusion_list and not any(
                interface == name if exact else interface.startswith(name) for interface in interface_names
            ):
                raise ValueError(f"{key} selector {selector} matches no local IPv4 interface")
    run(["bash", "-c", """
_load_env_skip_cluster="$2"
unset DGX_SPARK_ENV_LOADED
source "$1/scripts/connectx_env.sh" >/dev/null 2>&1 || exit 1
validate_local_network
if [[ "$NCCL_IB_DISABLE" == 0 && ! -d /dev/infiniband ]]; then
    echo "RDMA requires /dev/infiniband" >&2
    exit 1
fi
""", "cluster-network", str(request.root), "1" if proposed else "0"], environment=request.process_environment())
    cache = Path(settings["HF_CACHE"]).expanduser()
    if not cache.is_absolute() or ":" in str(cache):
        raise ValueError("effective HF_CACHE must be an absolute path without a colon")
    hub = cache / "hub"
    existing = next((candidate for candidate in (hub, *hub.parents) if candidate.exists()), hub)
    if not existing.is_dir() or not os.access(existing, os.R_OK | os.W_OK | os.X_OK, effective_ids=True):
        raise ValueError(f"effective cache path requires user access: {existing}")


def check_runtime(root: Path, settings: dict[str, str]) -> dict[str, object]:
    receipt = installed_receipt(root)
    if not receipt.get(CURRENT_RUNTIME):
        raise ValueError("managed runtime receipt required, run register with the original bundle or install a bundle")
    runtime = mapping(receipt[CURRENT_RUNTIME])
    source_id = string(receipt.get("source_sha256"))
    verified = run([sys.executable, "-I", "-B", "-c", SOURCE_CHECK_CODE, str(root)],
                   cwd=root, timeout=120).strip()
    if not CONTAINER_ID.fullmatch(source_id) or verified != source_id:
        raise ValueError("installed source differs from the registered release")
    image_id = settings["VLLM_IMAGE"]
    if not IMAGE_ID.fullmatch(image_id) or receipt.get("local_image_id") != image_id:
        raise ValueError("effective VLLM_IMAGE conflicts with the installed runtime receipt")
    constraint = root / "scripts/ray-runtime-constraints.txt"
    ray_pin = f"ray=={settings['RAY_VERSION']}"
    if settings["RAY_VERSION"] != runtime.get("ray_version") or ray_pin not in constraint.read_text().splitlines():
        raise ValueError("effective RAY_VERSION conflicts with the installed Ray pin")
    inspected = inspect_docker(["image", "inspect", image_id])
    if f"{inspected.get('Os')}/{inspected.get('Architecture')}" != runtime.get("platform"):
        raise ValueError(f"installed image platform differs from runtime receipt: {image_id}")
    declared_fingerprint = runtime.get("image_fingerprint")
    image_fingerprint = declared_fingerprint or receipt.get("installed_image_fingerprint")
    if not declared_fingerprint and inspected.get("Id") not in {
        runtime.get("image_config_digest"), runtime.get("image_manifest_digest"),
    }:
        raise ValueError(f"local image ID differs from the registered config and manifest digests: {image_id}")
    if image_fingerprint:
        process = subprocess.run(
            [sys.executable, "-B", str(root / "scripts/ray_image_fingerprint.py"), image_id],
            input=json.dumps(inspected), timeout=COMMAND_TIMEOUT, capture_output=True, text=True,
        )
        if process.returncode or process.stdout.strip() != image_fingerprint:
            raise ValueError(f"local image fingerprint differs from the registered runtime: {image_id}")
    if runtime.get("schema_version") != 1 or any(not runtime.get(key) for key in COMPATIBILITY_KEYS):
        raise ValueError("installed runtime receipt has missing compatibility fields")
    inputs = mapping(runtime["image_inputs"])
    for name, digest in inputs.items():
        path = Path(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"invalid registered image input: {name}")
        if hashlib.sha256((root / path).read_bytes()).hexdigest() != digest:
            raise ValueError(f"installed image input differs from the registered runtime: {name}")
    if hashlib.sha256((root / "requirements.lock").read_bytes()).hexdigest() != runtime["client_lock_sha256"]:
        raise ValueError("installed client lock differs from the registered runtime")
    client = json.loads(run(
        [str(root / ".venv/bin/python"), "-I", "-B", "-c", CLIENT_CHECK_CODE, str(root / "scripts")],
        cwd=root, timeout=150,
    ))
    if not receipt.get("client_distributions_sha256") or client != [
        runtime["python_implementation"], runtime["python_version"], receipt["client_distributions_sha256"],
    ]:
        raise ValueError("installed Python or distribution inventory differs from the registered runtime")
    return {**{key: runtime[key] for key in COMPATIBILITY_KEYS},
            "image": image_fingerprint or runtime.get("image_config_digest")}


def configure_probe(request: Request) -> bool:
    settings = effective_settings(request, proposed=True)
    check_host_settings(request, settings, proposed=True)
    if not os.access(request.root, os.W_OK | os.X_OK, effective_ids=True):
        raise ValueError(f"managed settings directory is not writable: {request.root}")
    return current_settings(request.root) != requested_settings(request)


def require_no_other_ray(request: Request) -> None:
    names = run(["docker", "ps", "--format", "{{.Names}}"]).splitlines()
    for name in names:
        if name == request.container_name:
            continue
        container = inspect_container(name)
        if container is not None and container.is_owned:
            raise ValueError(f"another Ray container is running on this node: {name}")


def require_ray_stopped(request: Request, container: Container | None) -> None:
    require_no_other_ray(request)
    if container is not None and (not container.is_owned or container.state not in {"exited", "created", "dead"}):
        raise ValueError("configure requires the selected Ray container to be stopped and ownership to be known")


@contextmanager
def resource_lock(settings: dict[str, str]) -> Iterator[int]:
    lock = Path(settings["CAMPAIGN_LOCK_FILE"]).expanduser()
    if not lock.is_absolute():
        raise ValueError(f"resource lock requires an absolute path: {lock}")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(lock, flags | os.O_CREAT | os.O_EXCL, 0o444)
    except FileExistsError:
        descriptor = os.open(lock, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"resource lock is not a regular file: {lock}")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"another operation holds the resource lock: {lock}") from error
        yield descriptor
    finally:
        os.close(descriptor)


def write_settings(request: Request) -> None:
    destination = request.root / SETTINGS_FILE
    with tempfile.NamedTemporaryFile(dir=request.root, prefix=f"{SETTINGS_FILE}.", delete=False) as handle:
        staged = Path(handle.name)
        try:
            handle.write(requested_settings(request))
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(staged, destination)
        finally:
            staged.unlink(missing_ok=True)


def require_owned(request: Request, container: Container | None, *, allow_stopped_topology_change: bool = False) -> None:
    if container is None:
        return
    if allow_stopped_topology_change and container.is_owned and container.state in {"created", "exited", "dead"}:
        return
    if not container.matches_topology(request) or container.state in {"paused", "restarting", "removing"}:
        raise ValueError(f"container ownership or topology mismatch for {request.container_name}. "
                         f"Observed state={container.state}, role={container.role}, endpoint={container.endpoint}, "
                         f"node IP={container.node_ip}. Select the matching profile or resolve the conflict.")


def check_start(request: Request, container: Container | None) -> tuple[dict[str, str], dict[str, object], bool]:
    require_owned(request, container, allow_stopped_topology_change=True)
    require_no_other_ray(request)
    if current_settings(request.root) != requested_settings(request):
        raise ValueError("managed host settings are stale, run configure")
    settings = effective_settings(request, proposed=False)
    check_host_settings(request, settings, proposed=False)
    runtime = check_runtime(request.root, settings)
    conforms = container is not None and container.state == "running" and (
        container.image_id == settings["VLLM_IMAGE"] and container.ray_version == settings["RAY_VERSION"]
        and bool(container.cache) and Path(container.cache).resolve() == Path(settings["HF_CACHE"]).resolve()
        and all(container.environment.get(key, "") == settings[key] for key in CONTAINER_ENV_KEYS)
    )
    return settings, runtime, conforms


def guard_head_stop(request: Request, container: Container | None) -> None:
    if request.role == "head" and container is not None and container.state == "running":
        outside = set(membership(request, container)) - set(request.allowed_members)
        if outside:
            raise ValueError(f"head has attached workers outside the selection: {', '.join(sorted(outside))}")


def launch(request: Request, settings: dict[str, str], descriptor: int, starting: bool) -> None:
    if not starting and "DGX_CLUSTER_EXPECTED_CONTAINER_ID" not in (
        request.root / "scripts/start_ray.sh"
    ).read_text(encoding="utf-8"):
        run(["docker", "rm", "-f", request.expected_container_id])
        if inspect_container(request.container_name) is not None:
            raise ValueError(f"container still present after stop: {request.container_name}")
        return
    environment = {
        **request.process_environment(), **settings, "DGX_CLUSTER_EXPECTED_CONTAINER_ID": request.expected_container_id,
        "CAMPAIGN_LOCK_FD": str(descriptor), "CAMPAIGN_LOCK_HELD": "1", "RESOURCE_LOCK_WAIT_SECONDS": "0",
        "RESOURCE_WAIT_TIMEOUT_SECONDS": "0",
    }
    environment.pop("DGX_SPARK_ENV_LOADED", None)
    args = [request.role] if starting else ["stop"]
    if starting and request.role == "worker":
        args.append(request.endpoint)
    output = run(["bash", str(request.root / "scripts/start_ray.sh"), *args], cwd=request.root,
                 environment=environment, timeout=600, pass_fds=(descriptor,), report_diagnostics=True)
    if output:
        print(output.rstrip(), file=sys.stderr)


def status(request: Request, container: Container | None) -> dict[str, object]:
    receipt = installed_receipt(request.root)
    if not request.root.exists():
        settings_state = "uninstalled"
    elif not supports_settings(request.root):
        settings_state = "unsupported"
    else:
        settings_state = "current" if current_settings(request.root) == requested_settings(request) else "stale"
    identity = receipt.get(CURRENT_RUNTIME)
    runtime = {key: identity.get(key) for key in (
        "ray_version", "image_fingerprint", "image_config_digest", "client_lock_sha256", "python_version",
    )} if isinstance(identity, dict) else None
    result: dict[str, object] = {
        "id": "", "state": "stopped", "settings": settings_state, "source": receipt.get("source_sha256"),
        "installed_runtime": runtime, "members": [],
    }
    if container is not None:
        result.update(id=container.identifier, state=container.state, role=container.role,
                      endpoint=container.endpoint, image=container.image_id,
                      topology_matches=container.matches_topology(request), ray=container.ray_version)
        if request.role == "head" and container.state == "running" and container.matches_topology(request):
            try:
                result["members"] = membership(request, container)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result["membership_error"] = str(error)
    return result


def execute(request: Request) -> dict[str, object]:
    if socket.gethostname().partition(".")[0].lower() != request.hostname.partition(".")[0].lower():
        raise ValueError(f"local hostname does not match inventory hostname {request.hostname}")
    if CONTAINER_NAME.fullmatch(request.container_name) is None or set(request.environment) - set(ENVIRONMENT_KEYS):
        raise ValueError("invalid container name or managed environment keys")
    container = inspect_container(request.container_name)
    action = request.action
    if action == "inspect":
        return status(request, container)
    if action == "membership":
        if container is None:
            raise ValueError("Ray head container is absent")
        live = membership(request, container)
        if set(live) != set(request.expected_members):
            raise ValueError(f"Ray membership {live} differs from expected {sorted(request.expected_members)}")
        return {"members": live}
    if action in {"configure-check", "configure-preflight", "configure"}:
        changed = configure_probe(request)
        if changed and action != "configure-check":
            require_ray_stopped(request, container)
            if action == "configure-preflight":
                check_idle(request.root)
        if changed and action == "configure":
            with resource_lock(effective_settings(request, proposed=True)):
                require_ray_stopped(request, inspect_container(request.container_name))
                check_idle(request.root)
                if configure_probe(request):
                    write_settings(request)
        return {"settings": "drift" if changed else "current"}
    if action not in {"start-check", "restart-check", "stop-check", "start", "stop"}:
        raise ValueError(f"invalid lifecycle action: {action}")
    require_owned(request, container, allow_stopped_topology_change=action in {"start-check", "restart-check", "start"})
    if action in {"stop-check", "restart-check", "stop"}:
        guard_head_stop(request, container)
    if action in {"start-check", "restart-check", "start"}:
        settings, runtime, conforms = check_start(request, container)
        if action == "start-check" and container is not None and container.state == "running" and not conforms:
            raise ValueError("the running container differs from the installed runtime or host settings, run restart")
        if action == "restart-check" or not conforms:
            check_idle(request.root)
        if action != "start":
            return {"runtime": runtime, "conforms": conforms}
    elif action == "stop-check":
        if container is not None and container.state == "running":
            check_idle(request.root)
        return {}
    else:
        if container is None:
            if request.expected_container_id:
                raise ValueError("container disappeared after preflight")
            return {}
        settings = effective_settings(request, proposed=False, require_loader=False)
    if (container.identifier if container is not None else "") != request.expected_container_id:
        raise ValueError("container identity changed after preflight, retry the command")
    with resource_lock(settings) as descriptor:
        locked_container = inspect_container(request.container_name)
        if locked_container != container:
            raise ValueError("container changed while acquiring the resource lock, retry the command")
        check_idle(request.root)
        if action == "stop":
            guard_head_stop(request, locked_container)
            launch(request, settings, descriptor, starting=False)
        else:
            current, _, conforms = check_start(request, locked_container)
            if current["CAMPAIGN_LOCK_FILE"] != settings["CAMPAIGN_LOCK_FILE"]:
                raise ValueError("resource lock path changed after preflight, retry the command")
            if locked_container is not None and locked_container.state == "running":
                if not conforms:
                    raise ValueError("running container differs from the planned state")
            else:
                launch(request, current, descriptor, starting=True)
    return {}


if __name__ == "__main__":
    try:
        options = json.loads(base64.b64decode(sys.argv[1], validate=True))
        print(json.dumps(execute(Request(**options)), sort_keys=True))
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"cluster node: {error}", file=sys.stderr)
        raise SystemExit(1) from error
