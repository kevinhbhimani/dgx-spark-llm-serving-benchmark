#!/usr/bin/env bash
set -euo pipefail

if (( $# != 1 )); then
  echo "usage: scripts/start_ray_node.sh <gx10-00|gx10-01|gx10-02|gx10-03>" >&2
  exit 2
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HEAD_IP=10.65.0.129
export RAY_PORT=6379
ROLE=worker
case "$1" in
  gx10-00) ROLE=head; RAY_NODE_IP="$HEAD_IP" ;;
  gx10-01) RAY_NODE_IP=10.65.0.130 ;;
  gx10-02) RAY_NODE_IP=10.65.0.131 ;;
  gx10-03) RAY_NODE_IP=10.65.0.132 ;;
  *) echo "[ray] unknown node '$1'; expected gx10-00, gx10-01, gx10-02, or gx10-03" >&2; exit 2 ;;
esac
export RAY_NODE_IP

if [[ "$ROLE" == head ]]; then
  exec "$HERE/start_ray.sh" head
fi
exec "$HERE/start_ray.sh" worker "$HEAD_IP:$RAY_PORT"
