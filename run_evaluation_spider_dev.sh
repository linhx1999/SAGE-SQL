#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
python_bin="${PYTHON_BIN:-$root/.venv/bin/python}"
if [[ -z "${PYTHON_BIN:-}" && ! -x "$python_bin" ]]; then
    python_bin=python3
fi
exec "$python_bin" "$root/evaluation/run_dev.py" spider "$@"
