#!/usr/bin/env bash
# Source this file to activate the installed client and benchmark settings.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  echo "[environment] use: source scripts/activate.sh" >&2
  exit 2
fi

_activate_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ ! -f "$_activate_root/.venv/bin/activate" || ! -x "$_activate_root/.venv/bin/python" ]]; then
  echo "[environment] missing client virtual environment in $_activate_root/.venv" >&2
  unset _activate_root
  return 1
fi
source "$_activate_root/.venv/bin/activate" || { unset _activate_root; return 1; }
export PYTHON="$_activate_root/.venv/bin/python" PYTHONNOUSERSITE=1
source "$_activate_root/scripts/connectx_env.sh" || { unset _activate_root; return 1; }
unset _activate_root
