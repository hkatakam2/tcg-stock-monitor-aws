#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "${REPO_ROOT}/state"

if [[ -x "${REPO_ROOT}/.venv/bin/python3" ]]; then
  PYTHON_BIN="${REPO_ROOT}/.venv/bin/python3"
else
  PYTHON_BIN="python3"
fi

export PYTHONPATH="${REPO_ROOT}"
export STATE_BACKEND="${STATE_BACKEND:-local}"

exec "${PYTHON_BIN}" -m src.handler "$@"
