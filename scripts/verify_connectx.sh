#!/usr/bin/env bash
# Verify local interfaces, routes, source addresses, peers, and requested RDMA.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/connectx_env.sh"
reject_solo_execution "ConnectX verification" || exit 2

echo "[verify] checking local network on $LOCAL_HOSTNAME"
validate_local_network

if [[ -n "$CX_IFACE" ]]; then
  IFS=',' read -ra interfaces <<<"$CX_IFACE"
  for interface in "${interfaces[@]}"; do
    ip -s link show "$interface" | sed -n '1,6p'
  done
fi
if [[ "$NCCL_IB_DISABLE" == "0" ]]; then
  rdma link show
fi
