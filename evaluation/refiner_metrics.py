"""Evaluate execution-driven Refiner transitions against gold denotations."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import multiprocessing as mp
import sqlite3
from pathlib import Path
from typing import Sequence

from func_timeout import FunctionTimedOut, func_timeout

if __package__:
    from .evaluation_utils import connect_sqlite_readonly
else:
    from evaluation_utils import connect_sqlite_readonly


def _execute_pair(predicted_sql: str, gold_sql: str, db_path: str) -> int:
    with closing(connect_sqlite_readonly(db_path)) as connection:
        cursor = connection.cursor()
        cursor.execute(predicted_sql)
        predicted_result = cursor.fetchall()
        cursor.execute(gold_sql)
        gold_result = cursor.fetchall()
    return int(set(predicted_result) == set(gold_result))


def _evaluate_one(task: tuple[int, str, str, str, float]) -> tuple[int, int]:
    idx, predicted_sql, gold_sql, db_path, timeout = task
    try:
        score = func_timeout(
            timeout,
            _execute_pair,
            args=(predicted_sql, gold_sql, db_path),
        )
    except (FunctionTimedOut, sqlite3.Error, OSError):
        score = 0
    return idx, score


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def summarize_transition_metrics(
    records: Sequence[dict],
    initial_scores: Sequence[int],
    final_scores: Sequence[int],
) -> dict:
    if not (len(records) == len(initial_scores) == len(final_scores)):
        raise ValueError("records and score vectors must have the same length")

    wrong_to_right = right_to_wrong = 0
    initially_wrong_changed = initially_right_changed = 0
    soft_initially_right = soft_preserved = 0
    subsets = {
        "null": {"count": 0, "initial_correct": 0, "final_correct": 0},
        "empty": {"count": 0, "initial_correct": 0, "final_correct": 0},
    }
    for record, initial, final in zip(records, initial_scores, final_scores):
        initial_sql = record.get("refiner_input_sql", record.get("final_sql", "")) or ""
        final_sql = record.get("pred", "") or ""
        changed = bool(record.get("refiner_fixed")) and initial_sql.strip() != final_sql.strip()
        if changed and not initial:
            initially_wrong_changed += 1
            wrong_to_right += int(bool(final))
        if changed and initial:
            initially_right_changed += 1
            right_to_wrong += int(not final)

        initial_assessment = (record.get("execution_history") or [{}])[0]
        codes = set(initial_assessment.get("anomaly_codes") or [])
        if initial_assessment.get("status") == "SOFT_ANOMALY" and initial:
            soft_initially_right += 1
            soft_preserved += int(bool(final))
        for name, selected_codes in (
            ("null", {"partial_null", "all_null_result"}),
            ("empty", {"empty_result"}),
        ):
            if codes & selected_codes:
                subsets[name]["count"] += 1
                subsets[name]["initial_correct"] += int(bool(initial))
                subsets[name]["final_correct"] += int(bool(final))

    total = len(records)
    for values in subsets.values():
        values["initial_ex"] = _rate(values["initial_correct"], values["count"])
        values["final_ex"] = _rate(values["final_correct"], values["count"])
    return {
        "records": total,
        "wrong_to_right": wrong_to_right,
        "right_to_wrong": right_to_wrong,
        "repair_success_rate": _rate(wrong_to_right, initially_wrong_changed),
        "regression_rate": _rate(right_to_wrong, initially_right_changed),
        "net_repair_gain": wrong_to_right - right_to_wrong,
        "net_repair_gain_percentage_points": (
            100 * (wrong_to_right - right_to_wrong) / total if total else None
        ),
        "semantic_preservation_rate": _rate(soft_preserved, soft_initially_right),
        "subsets": subsets,
    }


def _load_latest_records(path: Path, expected: int) -> list[dict]:
    latest = {}
    with path.open(encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            record = json.loads(line)
            idx = record.get("idx")
            if isinstance(idx, int) and not isinstance(idx, bool):
                latest[idx] = record
    return [latest.get(idx, {"idx": idx}) for idx in range(expected)]


def _evaluate_queries(
    queries: Sequence[str], examples: Sequence[dict], db_root: Path, cpus: int, timeout: float
) -> list[int]:
    tasks = []
    for idx, (query, example) in enumerate(zip(queries, examples)):
        gold = example.get("SQL", example.get("query"))
        if not isinstance(gold, str):
            raise ValueError(f"example {idx} has no gold SQL")
        db_id = example["db_id"]
        db_path = str(db_root / db_id / f"{db_id}.sqlite")
        tasks.append((idx, query or "SELECT SQL ERROR", gold, db_path, timeout))
    with mp.Pool(processes=cpus) as pool:
        results = pool.map(_evaluate_one, tasks)
    return [score for _, score in sorted(results)]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output_jsonl", required=True)
    parser.add_argument("--dataset_json", required=True)
    parser.add_argument("--db_root", required=True)
    parser.add_argument("--output_path", required=True)
    parser.add_argument("--num_cpus", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()

    examples = json.loads(Path(args.dataset_json).read_text(encoding="utf-8"))
    records = _load_latest_records(Path(args.output_jsonl), len(examples))
    initial = [
        record.get("refiner_input_sql", record.get("final_sql", "SELECT SQL ERROR"))
        or "SELECT SQL ERROR"
        for record in records
    ]
    final = [record.get("pred", "SELECT SQL ERROR") or "SELECT SQL ERROR" for record in records]
    initial_scores = _evaluate_queries(
        initial, examples, Path(args.db_root), args.num_cpus, args.timeout
    )
    final_scores = _evaluate_queries(
        final, examples, Path(args.db_root), args.num_cpus, args.timeout
    )
    metrics = summarize_transition_metrics(records, initial_scores, final_scores)
    Path(args.output_path).write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(metrics, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
