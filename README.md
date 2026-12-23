# SAGE-SQL

SAGE-SQL generates SQL for BIRD and Spider. It links question terms to columns,
connects tables through foreign keys (PCSL), and uses SQLite execution feedback
to repair queries.

## Setup

Run from the repository root with Python 3.10.

```bash
uv venv --python 3.10
source .venv/bin/activate
uv pip install -r requirements.txt
(cd evaluation && python -m nltk.downloader punkt punkt_tab)
```

Use an OpenAI-compatible endpoint or start one local vLLM server in a separate
terminal. Each script looks for weights in `models/<model-name>/` under the
repository root. Set `MODEL` to override the path.

```bash
# Choose one
bash start_Qwen3.6-35B-A3B.sh
bash start_Qwen2.5-Coder-7B-Instruct.sh
bash start_Ministral-3-14B-Reasoning-2512.sh
```

Inference defaults to `Qwen3.6-35B-A3B`. Set `MODEL_NAME` to the model served
by your endpoint. Use `EMPTY` only for a local server without authentication.

```bash
export OPENAI_API_BASE=http://127.0.0.1:8000/v1
export OPENAI_API_KEY=EMPTY
export MODEL_NAME=Qwen3.6-35B-A3B
```

## Run and evaluate

Download [BIRD](https://bird-bench.github.io/) or [Spider](https://yale-lily.github.io/spider).
Set `DATA_ROOT` to the directory containing the files for your dataset.

| Dataset | Inference | Evaluation |
|---|---|---|
| BIRD Dev | `dev.json`, `dev_tables.json`, `dev_databases/` | `dev.sql`, `dev.jsonl` |
| Spider Dev | `dev.json`, `tables.json`, `database/` | `dev_gold.sql` |

### BIRD Dev

```bash
export DATA_ROOT=../datasets/bird/dev OUTPUT_DIR=outputs/bird_main_01
bash run_exp_main_bird_dev.sh
bash run_evaluation_bird_dev.sh "$OUTPUT_DIR/predict_dev.json"
```

BIRD reports EX, R-VES and Soft-F1. Set `RVES_ITERATE_NUM` to change the
number of timing iterations (default 20).

### Spider Dev

```bash
export DATA_ROOT=../datasets/spider OUTPUT_DIR=outputs/spider_main_01
bash run_exp_main_spider_dev.sh
bash run_evaluation_spider_dev.sh "$OUTPUT_DIR/pred_dev.sql"
```

The bundled [Spider evaluator](https://github.com/taoyds/test-suite-sql-eval)
reports execution accuracy and exact match. Use the correct counts in new
reports to compute averages before rounding.

## Outputs and ablations

- Set `WORKERS`, `TEMPERATURE` and `MAX_TOKENS` to override inference defaults.
- Rerun with the same settings and `OUTPUT_DIR` to resume from `output.jsonl`.
  Use a fresh directory for a different model or configuration.
- Evaluation opens SQLite databases read-only. Use trusted predictions.
  Successful runs replace `evaluation.txt` beside the predictions.
- For ablations, start in a fresh shell with the model settings above. The
  [ablation launcher](run_ablation.sh) assigns separate output directories
  unless you set `OUTPUT_DIR`.

```bash
DATASET=bird_dev RUN_ID=run01 bash run_ablation.sh pcsl_guard
DATASET=spider_dev RUN_ID=run01 bash run_ablation.sh guard_only
```

[Archived results](eval_result/) · [Schema diagnostics](evaluate_pcsl_schema_diagnostics.py)
