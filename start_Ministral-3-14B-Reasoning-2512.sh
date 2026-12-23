#!/usr/bin/env bash

set -euo pipefail

# GPU settings
# Use the device IDs shown by nvidia-smi.
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES-0,1}"

# Model settings
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
MODEL="${MODEL:-$script_dir/models/Ministral-3-14B-Reasoning-2512}"
SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-$(basename "${MODEL%/}")}"

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"

MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
TENSOR_PARALLEL_SIZE="${TENSOR_PARALLEL_SIZE:-2}"
GPU_MEMORY_UTILIZATION="${GPU_MEMORY_UTILIZATION:-0.97}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-32}"

DTYPE="${DTYPE:-auto}"
KV_CACHE_DTYPE="${KV_CACHE_DTYPE:-auto}"

# Mistral format and parsers
TOKENIZER_MODE="${TOKENIZER_MODE:-mistral}"
CONFIG_FORMAT="${CONFIG_FORMAT:-mistral}"
LOAD_FORMAT="${LOAD_FORMAT:-mistral}"
REASONING_PARSER="${REASONING_PARSER:-mistral}"
TOOL_CALL_PARSER="${TOOL_CALL_PARSER:-mistral}"

ENABLE_AUTO_TOOL_CHOICE="${ENABLE_AUTO_TOOL_CHOICE:-true}"

# Check prerequisites
if [[ ! -d "$MODEL" ]]; then
    echo "Error: Model directory does not exist: $MODEL" >&2
    exit 1
fi

if ! command -v vllm >/dev/null 2>&1; then
    echo "Error: vllm was not found. Check your Python environment." >&2
    exit 1
fi

# Process management
VLLM_PGID=""

cleanup() {
    local i

    # Run cleanup only once, even if another signal arrives.
    trap - INT TERM EXIT
    set +e

    if [[ -z "$VLLM_PGID" ]]; then
        return
    fi

    echo ""
    echo "=========================================="
    echo " Stopping the vLLM server..."
    echo "=========================================="

    # Ask the entire process group to stop.
    kill -TERM -- "-${VLLM_PGID}" 2>/dev/null || true

    # Allow up to 10 seconds for shutdown.
    for ((i = 0; i < 10; i++)); do
        if ! kill -0 -- "-${VLLM_PGID}" 2>/dev/null; then
            break
        fi
        sleep 1
    done

    # Force any remaining processes to stop.
    if kill -0 -- "-${VLLM_PGID}" 2>/dev/null; then
        echo "Forcing the remaining vLLM processes to stop..."
        kill -KILL -- "-${VLLM_PGID}" 2>/dev/null || true
    fi

    # Reap the main process.
    wait "$VLLM_PGID" 2>/dev/null || true

    echo "=========================================="
    echo " vLLM cleanup complete."
    echo "=========================================="
}

# Let the EXIT trap handle cleanup after SIGINT or SIGTERM.
trap 'exit 130' INT
trap 'exit 143' TERM
trap cleanup EXIT

# Server arguments
VLLM_ARGS=(
    "$MODEL"
    --served-model-name "$SERVED_MODEL_NAME"
    --host "$HOST"
    --port "$PORT"
    --tensor-parallel-size "$TENSOR_PARALLEL_SIZE"
    --max-model-len "$MAX_MODEL_LEN"
    --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION"
    --max-num-seqs "$MAX_NUM_SEQS"
    --dtype "$DTYPE"
    --kv-cache-dtype "$KV_CACHE_DTYPE"
    --tokenizer-mode "$TOKENIZER_MODE"
    --config-format "$CONFIG_FORMAT"
    --load-format "$LOAD_FORMAT"
    --reasoning-parser "$REASONING_PARSER"
    --tool-call-parser "$TOOL_CALL_PARSER"
)

if [[ "$ENABLE_AUTO_TOOL_CHOICE" == "true" ]]; then
    VLLM_ARGS+=(--enable-auto-tool-choice)
fi

# Start the server
echo "=========================================="
echo " Starting the vLLM server"
echo "=========================================="
echo "Model: $SERVED_MODEL_NAME"
echo "GPU: $CUDA_VISIBLE_DEVICES"
echo "TP: $TENSOR_PARALLEL_SIZE"
echo "Maximum context length: $MAX_MODEL_LEN"
echo "GPU memory utilization: $GPU_MEMORY_UTILIZATION"
echo "Maximum concurrent sequences: $MAX_NUM_SEQS"
echo "Server address: $HOST:$PORT"
echo "=========================================="

# Start a separate session and process group for vLLM.
setsid vllm serve "${VLLM_ARGS[@]}" &

VLLM_PGID=$!

echo "vLLM process ID: $VLLM_PGID"

# Return the server exit status.
wait "$VLLM_PGID"
