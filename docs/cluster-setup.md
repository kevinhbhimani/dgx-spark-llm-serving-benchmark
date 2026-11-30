# DGX Spark Ray cluster setup

Start one Ray head on a DGX Spark and join any workers to its Ray address. Ray reports live membership and GPU resources. Each participating DGX Spark contributes one GPU.

## Administrator prerequisites

- Install the GPU driver, Docker Engine, and NVIDIA Container Toolkit. Give the benchmark account Docker daemon access, including access to host networking, host IPC, `IPC_LOCK`, unlimited memlock, and `/dev/infiniband` for RDMA.
- Configure firmware, IP addresses, routes, and firewall rules for Ray traffic between all cluster hosts. Use a switched network for clusters with more than two hosts. For two directly connected systems, see NVIDIA's [Connect Two Sparks playbook](https://github.com/NVIDIA/dgx-spark-playbooks/tree/main/nvidia/connect-two-sparks).
- Install Python 3.12 with venv support, Git for source checkouts, and `iproute2` tooling including `rdma` for RDMA runs.
- Provide writable cache and output paths. Grant journal access for postmortem diagnostics when site policy permits it.

## Prepare each node

Use the same source revision, vLLM image, and pinned Ray version on each host. For an offline installation, follow the [offline bundle guide](../offline/README.md). Install the locked client environment on the head.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
PYTHONNOUSERSITE=1 .venv/bin/python scripts/check_environment.py
```

Each host mounts its own Hugging Face cache. The default path is `$HOME/.cache/huggingface-$UID`. Set `HF_CACHE` in each host's repo-local `.env` to use another writable directory. Only the head needs `HF_TOKEN` to download gated models. Ray transfers the pinned snapshots to workers.

## Select the local network

| Setting | Effect |
| --- | --- |
| `RAY_NODE_IP` | Local IPv4 address advertised to Ray. Set it on multihomed hosts to select a fabric. |
| `RAY_PORT` | Ray head port, default `6379`. |
| `CX_IFACE` | Optional comma-separated local IPv4 interface names. The first supplies the head IP if `RAY_NODE_IP` is unset. This list defaults `NCCL_SOCKET_IFNAME` and `GLOO_SOCKET_IFNAME`. |
| `NCCL_IB_DISABLE` | `0` requests RDMA. Set `1` in the launch and benchmark environments to use TCP sockets. |
| `NCCL_IB_HCA` | Optional RDMA device selectors such as `mlx5_0:1,mlx5_1:1`. |
| `NCCL_IB_GID_INDEX`, `NCCL_NET_PLUGIN` | Optional NCCL RoCE GID and plugin selections. |

With no address or interface specified, the head uses Ray's local IPv4 selection and a worker uses the route to the head. The launcher prints the selected address in its container log. With no socket interface selectors, NCCL and Gloo select their interfaces.

Run the local checks on each host.

```bash
scripts/verify_connectx.sh
```

The command checks IPv4 availability on explicit `CX_IFACE` interfaces and active RDMA ports when RDMA is enabled. Ray startup checks membership. The [all-reduce gate](rdma-readiness.md) checks end-to-end transport and performance across the GPU nodes.

## Start one cluster

```bash
# Head on 192.0.2.10
RAY_NODE_IP=192.0.2.10 scripts/start_ray.sh head

# Each worker, from its own host
scripts/start_ray.sh worker 192.0.2.10:6379

# Head
docker exec vllm-spark ray status
```

Replace the example address with the head's reachable IPv4 address or DNS name. Workers can also read the join endpoint from `RAY_ADDRESS`. The head alone forms a one-node Ray cluster. For a head-only campaign, select `CAMPAIGN_CONFIGS=single`. A direct single-node sweep can use the existing Ray container with `SINGLE_CONTAINER=ray`.

On a head-only host without active RDMA, use TCP mode for Ray startup and the campaign.

```bash
NCCL_IB_DISABLE=1 scripts/start_ray.sh head
NCCL_IB_DISABLE=1 CAMPAIGN_CONFIGS=single scripts/run_job.sh
```

Run `scripts/start_ray.sh stop` on each participating host to stop its local container.

## Run two clusters concurrently

Use disjoint hosts and a different head address for each cluster. The same port can be used on different heads.

| Host | Command |
| --- | --- |
| A, 192.0.2.10 | `RAY_NODE_IP=192.0.2.10 scripts/start_ray.sh head` |
| B | `scripts/start_ray.sh worker 192.0.2.10:6379` |
| C, 192.0.2.20 | `RAY_NODE_IP=192.0.2.20 scripts/start_ray.sh head` |
| D | `scripts/start_ray.sh worker 192.0.2.20:6379` |

Run benchmarks on A and C with separate `OUT_DIR` paths. The benchmark assumes exclusive use of each host's GPU and local serving container.

## Choose tensor and pipeline parallelism

| Label | vLLM tensor parallel size | vLLM pipeline parallel size | DGX Sparks used |
| --- | ---: | ---: | ---: |
| `single` | 1 | 1 | 1 |
| `tp4` | 4 | 1 | 4 |
| `pp3` | 1 | 3 | 3 |
| `tp2pp2` | 2 | 2 | 4 |

For distributed runs, the number of live Ray GPU nodes must equal TP × PP. Select a configuration supported by the checkpoint and the installed vLLM runtime. Add labels to the desired model entries in `configs/models.yaml` or a copy selected with `MODELS_YAML`. Select the labels for a campaign with `CAMPAIGN_CONFIGS`. Each campaign uses one distributed GPU count plus optional `single` runs.

```bash
# With a model matrix that includes tp2pp2 for the selected models
MODELS_YAML=/path/to/four-spark-models.yaml CAMPAIGN_CONFIGS='single tp2pp2' \
  PLAN_ONLY=1 scripts/run_job.sh
```

The plan checks inputs without starting containers or GPU work. Run readiness and the campaign from the head. A campaign records the Ray runtime identity. Use a fresh output directory when Ray membership or runtime changes. See the [campaign runbook](campaign-runbook.md).
