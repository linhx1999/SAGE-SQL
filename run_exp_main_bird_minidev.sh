#!/usr/bin/env bash
set -euo pipefail

export OPENAI_API_BASE="${OPENAI_API_BASE:-http://127.0.0.1:8000/v1}"
export OPENAI_API_KEY="${OPENAI_API_KEY:-EMPTY}"

export TEMPERATURE="${TEMPERATURE:-0.6}"
export MODEL_NAME="${MODEL_NAME:-Qwen3.6-35B-A3B}"

DATA_ROOT="${DATA_ROOT:-../datasets/bird/MINIDEV}"
DATASET="${DATASET:-bird_minidev}"
export MAX_TOKENS="${MAX_TOKENS:-16384}"
MODEL_TAG="${MODEL_TAG:-${MODEL_NAME//\//_}}"
RUN_ID="${RUN_ID:-run01}"
RUN_TAG="${RUN_TAG:-main_temp${TEMPERATURE}_${RUN_ID}}"
OUTPUT_DIR="${OUTPUT_DIR:-outputs/sagesql_${DATASET}_${MODEL_TAG}_${RUN_TAG}}"
WORKERS="${WORKERS:-8}"

cd "$(dirname "${BASH_SOURCE[0]}")"
mkdir -p "${OUTPUT_DIR}"
exec "${PYTHON_BIN:-python}" run.py \
    --dataset "${DATASET}" \
    --data_root "${DATA_ROOT}" \
    --output_dir "${OUTPUT_DIR}" \
    --max_tokens "${MAX_TOKENS}" \
    --workers "${WORKERS}" \
    "$@"
