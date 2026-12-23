"""Validate Dev exports and publish a complete report beside the predictions."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def data_path(name: str, default: Path) -> Path:
    return Path(os.getenv(name) or default).expanduser().resolve(strict=True)


def gold_databases(gold: Path, database: Path) -> list[str]:
    names = []
    for index, line in enumerate(gold.read_text(encoding="utf-8").splitlines(), 1):
        fields = line.strip().split("\t")
        if len(fields) != 2 or not all(field.strip() for field in fields):
            raise ValueError(f"{gold} line {index} must contain SQL and a database ID")
        names.append(fields[1])
    if not names:
        raise ValueError(f"Empty gold file: {gold}")
    for name in sorted(set(names)):
        path = database / name / f"{name}.sqlite"
        if not path.is_file():
            raise ValueError(f"Missing SQLite database: {path}")
    return names


def validate_bird(pred: Path, difficulty: Path, names: list[str]) -> None:
    # The BIRD evaluators iterate JSON values in file order and zip with gold.
    pairs = json.loads(pred.read_text(encoding="utf-8"), object_pairs_hook=list)
    rows = difficulty.read_text(encoding="utf-8").splitlines()
    if not isinstance(pairs, list) or len(pairs) != len(names) or len(rows) != len(names):
        raise ValueError("BIRD predictions, gold and difficulty rows must have equal counts")
    levels = set()
    for i, (pair, line, name) in enumerate(zip(pairs, rows, names)):
        if not isinstance(pair, tuple) or pair[0] != str(i):
            raise ValueError(f"Expected ordered BIRD prediction key {i}")
        value = pair[1]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Invalid BIRD prediction at index {i}")
        sql, sep, db = value.partition("\t----- bird -----\t")
        if not sql.strip() or (sep and db != name):
            raise ValueError(f"Invalid SQL or mismatched database at index {i}")
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("db_id", name) != name:
            raise ValueError(f"Invalid difficulty row or mismatched database at index {i}")
        if not isinstance(row.get("difficulty"), str):
            raise ValueError(f"Invalid difficulty at index {i}")
        levels.add(row["difficulty"])
    if levels != {"simple", "moderate", "challenging"}:
        raise ValueError("BIRD Dev requires simple, moderate and challenging examples")


def run_evaluator(script: str, *args: str | Path) -> None:
    subprocess.run([sys.executable, "-u", script, *args], cwd=HERE, check=True)


def bird(pred: Path, root: Path, report: Path) -> None:
    gold = data_path("GOLD_PATH", root / "dev.sql")
    database = data_path("DB_DIR", root / "dev_databases")
    difficulty = data_path("DIFF_JSON_PATH", root / "dev.jsonl")
    validate_bird(pred, difficulty, gold_databases(gold, database))
    cpus = int(os.getenv("NUM_CPUS", "16"))
    timeout = float(os.getenv("META_TIME_OUT", "30"))
    repeats = int(os.getenv("RVES_ITERATE_NUM", "20"))
    if cpus < 1 or repeats < 1 or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("NUM_CPUS, META_TIME_OUT and RVES_ITERATE_NUM must be positive")
    common = [
        "--predicted_sql_path", pred, "--ground_truth_path", gold,
        "--db_root_path", str(database) + os.sep, "--diff_json_path", difficulty,
        "--sql_dialect", "SQLite", "--num_cpus", str(cpus),
        "--meta_time_out", str(timeout), "--output_log_path", report,
    ]
    for metric, script in (("EX", "ex"), ("R-VES", "ves"), ("Soft-F1", "f1")):
        extra = ["--iterate_num", str(repeats)] if script == "ves" else []
        run_evaluator(f"evaluation_{script}.py", *common, *extra)
        if f"Finished {metric} evaluation" not in report.read_text(encoding="utf-8").splitlines():
            raise ValueError(f"Incomplete BIRD report for {metric}")


def spider(pred: Path, root: Path, report: Path) -> None:
    gold = data_path("GOLD_PATH", root / "dev_gold.sql")
    database = data_path("DB_DIR", root / "database")
    tables = data_path("TABLE_PATH", root / "tables.json")
    names = gold_databases(gold, database)
    rows = pred.read_text(encoding="utf-8").splitlines()
    if len(rows) != len(names):
        raise ValueError(f"Row count mismatch: gold={len(names)}, predictions={len(rows)}")
    for i, row in enumerate(rows, 1):
        if not row.strip() or "\t" in row.strip():
            raise ValueError(f"Expected a single SQL statement without tabs on line {i}")
    run_evaluator(
        "evaluation_spider.py", "--gold", gold, "--pred", pred,
        "--db", database, "--table", tables, "--etype", "all",
        "--keep_distinct", "--output_log_path", report,
    )


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in {"bird", "spider"}:
        sys.exit("Usage: run_dev.py {bird,spider} [prediction]")
    dataset = sys.argv[1]
    default_root = ROOT.parent / "datasets" / ("bird/dev" if dataset == "bird" else "spider")
    parser = argparse.ArgumentParser(
        prog=f"run_evaluation_{dataset}_dev.sh",
        description="Write evaluation.txt next to the prediction file. Set DATA_ROOT to override the dataset directory.",
    )
    parser.add_argument(
        "prediction", nargs="?", default=os.getenv("PREDICTED_SQL_PATH"),
        metavar="predict_dev.json" if dataset == "bird" else "pred_dev.sql",
        help="Prediction file (defaults to PREDICTED_SQL_PATH)",
    )
    args = parser.parse_args(sys.argv[2:])
    if not args.prediction:
        parser.error("Provide a prediction file or set PREDICTED_SQL_PATH")
    try:
        pred = Path(args.prediction).expanduser().resolve(strict=True)
        if not pred.is_file():
            raise ValueError(f"Expected a prediction file: {pred}")
        output = pred.with_name("evaluation.txt")
        if output == pred or output.is_relative_to((ROOT / "eval_result").resolve()):
            raise ValueError(f"Refusing to overwrite a prediction or archived report: {output}")
        root = Path(os.getenv("DATA_ROOT") or default_root).expanduser()
        with tempfile.TemporaryDirectory(dir=pred.parent, prefix=".eval-") as folder:
            report = Path(folder) / "evaluation.txt"
            evaluator = bird if dataset == "bird" else spider
            evaluator(pred, root, report)
            if not report.is_file() or not report.stat().st_size:
                raise ValueError("Evaluator produced no report")
            report.replace(output)
        print(f"Completed: {output}")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    except subprocess.CalledProcessError as exc:
        sys.exit(f"{exc.cmd[2]} failed (exit {exc.returncode})")


if __name__ == "__main__":
    main()
