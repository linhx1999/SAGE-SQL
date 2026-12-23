# -*- coding: utf-8 -*-
from __future__ import annotations

from core import generation_cost

import argparse
import concurrent.futures
from itertools import islice
import json
import os
import queue
import sys
import time
import traceback

from tqdm import tqdm

from core.api_config import MODEL_NAME
from core.chat_manager import ChatManager
from core.json_response import InvalidJSONObject
from core.llm import EmptyLLMResponseError, LLMCallError, TokenLimitExceededError
from core.const import DEFAULT_REFINER_MAX_ATTEMPTS, PCSL_MAX_ROUND, SYSTEM_NAME
from core.datasets import DatasetLayout, available_datasets, resolve_dataset
from core.utils import (
    FAILED_PREDICTION_SQL,
    build_bird_predictions,
    build_spider_predictions,
    has_usable_prediction,
    load_json_file,
    load_output_records,
    summarize_output_records,
    write_json_atomic,
    write_lines_atomic,
)


def init_spider_message(idx: int, item: dict) -> dict:
    """Build a runtime message without copying gold SQL into model state."""
    user_message = {
        "idx": idx,
        "question_id": item.get("question_id", idx),
        "db_id": item["db_id"],
        "query": item["question"],
        "extracted_schema": {},
        "difficulty": item.get("difficulty", "unknown"),
        "send_to": SYSTEM_NAME,
    }
    if "evidence" in item:
        user_message["evidence"] = item.get("evidence")
    return user_message


def init_bird_message(
    idx: int,
    item: dict,
    use_gold_schema: bool = False,
) -> dict:
    """Build one BIRD runtime message using the TRACE-SQL input contract."""
    db_id = item["db_id"]
    query = item["question"]
    gold_schema = {}
    if use_gold_schema:
        gold_schema_path = "./data/bird/dev_gold_schema.json"
        all_gold_schema = (
            load_json_file(gold_schema_path)
            if os.path.exists(gold_schema_path)
            else {}
        )
        key = f"{db_id.strip()}\t{query.strip()}"
        if key not in all_gold_schema:
            raise ValueError(f"Can't find gold schema for {key}")
        gold_schema = all_gold_schema[key]

    user_message = {
        "idx": idx,
        "question_id": item.get("question_id", idx),
        "db_id": db_id,
        "query": query,
        "extracted_schema": gold_schema,
        "difficulty": item.get("difficulty", "simple"),
        "send_to": SYSTEM_NAME,
    }
    if "evidence" in item:
        user_message["evidence"] = item.get("evidence")
    return user_message


def summarize_pcsl_records(records: list[dict]) -> dict:
    """Aggregate PCSL closure, validation, and repair telemetry."""

    summary = {
        "records": len(records),
        "closure": {
            "status_counts": {},
            "closed_records": 0,
            "disconnected_fallbacks": 0,
            "skipped_records": 0,
            "records_with_bridges": 0,
            "bridge_tables_added": 0,
            "ambiguous_records": 0,
            "invalid_selector_columns": 0,
        },
        "join_validation": {
            "checks": 0,
            "valid_checks": 0,
            "fatal_checks": 0,
            "records_finally_valid": 0,
        },
        "join_path_repair": {
            "attempts": 0,
            "accepted_candidates": 0,
            "records_successful_after_repair": 0,
        },
    }
    for record in records:
        linking = record.get("schema_linking") or {}
        status = linking.get("status", "")
        status_key = str(status or "missing")
        status_counts = summary["closure"]["status_counts"]
        status_counts[status_key] = status_counts.get(status_key, 0) + 1
        if status == "closed":
            summary["closure"]["closed_records"] += 1
        elif status == "disconnected_fallback":
            summary["closure"]["disconnected_fallbacks"] += 1
        elif str(status).startswith("skipped"):
            summary["closure"]["skipped_records"] += 1
        bridges = linking.get("bridge_tables") or []
        if bridges:
            summary["closure"]["records_with_bridges"] += 1
            summary["closure"]["bridge_tables_added"] += len(bridges)
        if linking.get("ambiguous"):
            summary["closure"]["ambiguous_records"] += 1
        summary["closure"]["invalid_selector_columns"] += len(
            linking.get("invalid_selector_columns") or []
        )

        validations = record.get("join_validation_history") or []
        summary["join_validation"]["checks"] += len(validations)
        summary["join_validation"]["valid_checks"] += sum(
            bool(validation.get("valid")) for validation in validations
        )
        summary["join_validation"]["fatal_checks"] += sum(
            not bool(validation.get("valid")) for validation in validations
        )
        if validations and validations[-1].get("valid"):
            summary["join_validation"]["records_finally_valid"] += 1

        repairs = record.get("join_path_repair_history") or []
        summary["join_path_repair"]["attempts"] += len(repairs)
        summary["join_path_repair"]["accepted_candidates"] += sum(
            bool(repair.get("accepted")) for repair in repairs
        )
        if repairs and validations and validations[-1].get("valid"):
            summary["join_path_repair"]["records_successful_after_repair"] += 1
    return summary


def summarize_sage_refine_records(records: list[dict]) -> dict:
    """Aggregate execution-driven Refiner telemetry."""

    summary = {
        "records": len(records),
        "variant_counts": {},
        "trigger_counts": {},
        "execution_status_counts": {},
        "anomaly_counts": {},
        "repairs": {
            "attempts": 0,
            "generated": 0,
            "accepted": 0,
            "rejected": 0,
        },
        "final": {"success": 0, "failed": 0, "partial_null": 0},
    }
    for record in records:
        variant = record.get("refiner_variant", "missing")
        variants = summary["variant_counts"]
        variants[variant] = variants.get(variant, 0) + 1
        for assessment in record.get("execution_history") or []:
            status = assessment.get("status", "missing")
            statuses = summary["execution_status_counts"]
            statuses[status] = statuses.get(status, 0) + 1
            for code in assessment.get("anomaly_codes") or []:
                anomalies = summary["anomaly_counts"]
                anomalies[code] = anomalies.get(code, 0) + 1
        for repair in record.get("refinement_history") or []:
            summary["repairs"]["attempts"] += 1
            trigger = repair.get("trigger", "missing")
            triggers = summary["trigger_counts"]
            triggers[trigger] = triggers.get(trigger, 0) + 1
            decision = repair.get("decision", "missing")
            if decision in {"generated", "accepted", "rejected"}:
                summary["repairs"][decision] += 1
        status = record.get("status")
        if status in {"success", "failed"}:
            summary["final"][status] += 1
        final_validation = record.get("final_validation") or {}
        if "partial_null" in (final_validation.get("anomaly_codes") or []):
            summary["final"]["partial_null"] += 1
    return summary


def _build_user_message(
    dataset_name: str,
    idx: int,
    item: dict,
    use_gold_schema: bool,
) -> dict:
    if dataset_name == "spider":
        return init_spider_message(idx, item)
    if dataset_name == "bird":
        return init_bird_message(idx, item, use_gold_schema=use_gold_schema)
    raise NotImplementedError(dataset_name)


def _run_example(
    chat_manager: ChatManager,
    dataset_name: str,
    idx: int,
    item: dict,
    use_gold_schema: bool,
) -> dict | None:
    activate_logging = getattr(chat_manager, "activate_logging", None)
    if activate_logging is not None:
        activate_logging()
    user_message = _build_user_message(
        dataset_name,
        idx,
        item,
        use_gold_schema,
    )
    offline = {key: user_message.pop(key) for key in ("difficulty", "ground_truth") if key in user_message}
    started_at = time.monotonic()
    cost_record = generation_cost.begin_question(idx, item["db_id"])
    cost_record["status"] = "failed"
    try:
        chat_manager.start(user_message)
        cost_record["status"] = "success" if has_usable_prediction(user_message) else "failed"
    except (TokenLimitExceededError, InvalidJSONObject) as exc:
        cost_record["exception_class"] = type(exc).__name__
        user_message.update(
            status="failed",
            pred=FAILED_PREDICTION_SQL,
            final_sql=FAILED_PREDICTION_SQL,
            failure={"stage": user_message.get("send_to", "unknown"),
                     "exception_class": type(exc).__name__, "message": str(exc)},
        )
        print(f"Generation failed at idx={idx} after response retries: {exc}", flush=True)
    except (LLMCallError, EmptyLLMResponseError) as exc:
        # The API trace records the failure. Leave the question pending for the next invocation.
        cost_record["exception_class"] = type(exc).__name__
        print(f"Skipping idx={idx} after LLM failure; leaving it pending: {exc}", flush=True)
        return None
    except Exception as exc:
        cost_record["exception_class"] = type(exc).__name__
        traceback.print_exc()
        user_message["failure"] = {
            "stage": user_message.get("send_to", "unknown"),
            "exception_class": type(exc).__name__,
            "message": str(exc),
        }
        user_message["status"] = "failed"
        print(f"Exception: {exc}, sleep 20 seconds.", flush=True)
        time.sleep(20)
    finally:
        user_message["exec_time"] = time.monotonic() - started_at
        cost_record["exec_time"] = user_message["exec_time"]
        user_message["execution_id"] = cost_record["execution_id"]
        generation_cost.append("question_costs.jsonl", cost_record)

    if not has_usable_prediction(user_message):
        user_message.setdefault(
            "failure",
            {
                "stage": user_message.get("send_to", "unknown"),
                "exception_class": "IncompletePrediction",
                "message": "pipeline finished without a usable SQL prediction",
            },
        )
        user_message["status"] = "failed"
    user_message.pop("desc_str", None)
    user_message.pop("fk_str", None)
    user_message.pop("send_to", None)
    return {**user_message, **offline}


def run_batch(
    dataset: DatasetLayout,
    output_dir: str,
    start_pos: int = 0,
    use_gold_schema: bool = False,
    without_selector: bool = False,
    execution_timeout: float = 30.0,
    execution_row_limit: int = 5,
    max_tokens: int | None = None,
    enable_pcsl: bool = True,
    preserve_mixed_nulls: bool = True,
    workers: int = 1,
    disable_guard: bool = True,
    guard_only: bool = False,
    refiner_max_attempts: int = DEFAULT_REFINER_MAX_ATTEMPTS,
    progressive_repair: bool = True,
    aggregate_probe: bool = True,
) -> None:
    """Run SAGE-SQL with TRACE-SQL-compatible inputs and output artifacts."""
    _run_batch(
        dataset, output_dir, start_pos=start_pos, use_gold_schema=use_gold_schema,
        without_selector=without_selector, execution_timeout=execution_timeout, execution_row_limit=execution_row_limit,
        max_tokens=max_tokens, enable_pcsl=enable_pcsl and not guard_only, preserve_mixed_nulls=preserve_mixed_nulls,
        workers=workers,
        disable_guard=disable_guard and not guard_only, guard_only=guard_only, refiner_max_attempts=refiner_max_attempts,
        progressive_repair=progressive_repair,
        aggregate_probe=progressive_repair and aggregate_probe,
    )


@generation_cost.log_run
def _run_batch(dataset: DatasetLayout, output_dir: str, *, start_pos: int, use_gold_schema: bool,
               without_selector: bool, execution_timeout: float, execution_row_limit: int, max_tokens: int | None,
               enable_pcsl: bool, preserve_mixed_nulls: bool, workers: int,
               disable_guard: bool, guard_only: bool, refiner_max_attempts: int,
               progressive_repair: bool, aggregate_probe: bool) -> None:
    from core.llm import init_llm_params

    if workers <= 0:
        raise ValueError("workers must be greater than 0")
    if refiner_max_attempts < 0:
        raise ValueError("refiner_max_attempts must be non-negative")
    init_llm_params(my_max_tokens=max_tokens)
    dataset_name = dataset.dataset_name
    dataset_mode = dataset.dataset_mode
    input_file = str(dataset.input_file)
    db_path = str(dataset.db_path)
    tables_json_path = str(dataset.tables_json_path)
    os.makedirs(output_dir, exist_ok=True)
    output_file = os.path.join(output_dir, "output.jsonl")
    log_file = os.path.join(output_dir, "api_trace.jsonl")

    all_examples = dataset.load_examples()
    output_records = load_output_records(output_file)
    finished_ids = {
        record["idx"] for record in output_records
        if isinstance(record.get("idx"), int) and not isinstance(record["idx"], bool)
    }
    unfinished_ids = [
        idx
        for idx in range(len(all_examples))
        if idx >= start_pos and idx not in finished_ids
    ]
    print(f"len(unfinished_data) = {len(unfinished_ids)}")

    batch = [
        (idx, item)
        for idx, item in enumerate(all_examples)
        if idx in unfinished_ids
    ]
    time.sleep(2)
    run_time_start = time.time()

    needs_separator = False
    if os.path.exists(output_file) and os.path.getsize(output_file):
        with open(output_file, "rb") as existing_fp:
            existing_fp.seek(-1, os.SEEK_END)
            needs_separator = existing_fp.read(1) != b"\n"

    with open(output_file, "a+", encoding="utf-8") as output_fp:
        if needs_separator:
            output_fp.write("\n")
            output_fp.flush()
            os.fsync(output_fp.fileno())

        total_num = len(batch)
        active_workers = min(workers, total_num) if total_num else 0

        pipeline_options = {
            "without_selector": without_selector,
            "enable_pcsl": enable_pcsl,
            "disable_guard": disable_guard,
            "guard_only": guard_only,
            "preserve_mixed_nulls": preserve_mixed_nulls,
            "refiner_max_attempts": refiner_max_attempts,
            "progressive_repair": progressive_repair,
            "aggregate_probe": aggregate_probe,
        }

        def write_result(user_message: dict | None, completed: int) -> None:
            if user_message is None:
                print(f"Skipped {completed}/{total_num}; no checkpoint written", flush=True)
                return
            user_message.update(pipeline_options)
            output_fp.write(json.dumps(user_message, ensure_ascii=False) + "\n")
            output_fp.flush()
            os.fsync(output_fp.fileno())
            print(f"\n\ndeal {completed}/{total_num} done!\n\n")

        manager_kwargs = {
            "data_path": db_path,
            "tables_json_path": tables_json_path,
            "dataset_name": dataset_name,
            "dataset_path": input_file,
            "dataset_mode": dataset_mode,
            "model_name": MODEL_NAME,
            "lazy": True,
            "execution_timeout": execution_timeout,
            "execution_row_limit": execution_row_limit,
            **pipeline_options,
        }

        if dataset.dataset == "bird_dev":
            # Keep the BIRD ablation budget independent of the PCSL/Guard switches.
            manager_kwargs["max_rounds"] = PCSL_MAX_ROUND

        if active_workers == 0:
            pass
        elif active_workers == 1:
            chat_manager = ChatManager(log_path=log_file, **manager_kwargs)
            iterator = tqdm(enumerate(batch), total=total_num)
            for cur_idx, (idx, item) in iterator:
                print(f"\n\nprocessing: {cur_idx}/{total_num}\n\n", flush=True)
                user_message = _run_example(
                    chat_manager,
                    dataset_name,
                    idx,
                    item,
                    use_gold_schema,
                )
                write_result(user_message, cur_idx + 1)
        else:
            managers = queue.Queue()
            for worker_idx in range(active_workers):
                managers.put(
                    ChatManager(
                        log_path=log_file,
                        check_network=worker_idx == 0,
                        **manager_kwargs,
                    )
                )

            def run_with_manager(idx: int, item: dict) -> dict | None:
                manager = managers.get()
                try:
                    return _run_example(
                        manager,
                        dataset_name,
                        idx,
                        item,
                        use_gold_schema,
                    )
                finally:
                    managers.put(manager)

            with concurrent.futures.ThreadPoolExecutor(
                max_workers=active_workers,
                thread_name_prefix="sage-sql",
            ) as executor, tqdm(total=total_num) as progress:
                remaining = iter(batch)
                pending = {
                    executor.submit(run_with_manager, idx, item)
                    for idx, item in islice(remaining, active_workers)
                }
                while pending:
                    done, pending = concurrent.futures.wait(
                        pending, return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for future in done:
                        progress.update()
                        write_result(future.result(), progress.n)
                    pending.update(
                        executor.submit(run_with_manager, idx, item)
                        for idx, item in islice(remaining, len(done))
                    )
        print(f"Result dump into {output_file}", file=sys.stdout, flush=True)

    run_time = time.time() - run_time_start
    print(f"Elapsed time: {run_time} seconds")
    if dataset_name == "bird":
        write_json_atomic(
            os.path.join(output_dir, "run_time.json"),
            {"run_time": run_time},
        )

    output_records = load_output_records(output_file)
    coverage = summarize_output_records(output_records, len(all_examples))
    print(
        "Output coverage: "
        f"completed={len(coverage['completed'])}, "
        f"failed={len(coverage['failed'])}, "
        f"missing={len(coverage['missing'])}, "
        f"duplicates={len(coverage['duplicates'])}, "
        f"out_of_range={len(coverage['out_of_range'])}",
        flush=True,
    )

    if enable_pcsl:
        write_json_atomic(
            os.path.join(output_dir, "pcsl_summary.json"),
            summarize_pcsl_records(output_records),
        )

    write_json_atomic(
        os.path.join(output_dir, "sage_refine_summary.json"),
        summarize_sage_refine_records(output_records),
    )

    if dataset_name == "bird":
        evaluation_path = os.path.join(
            output_dir,
            f"predict_{dataset_mode}.json",
        )
        write_json_atomic(
            evaluation_path,
            build_bird_predictions(output_records, all_examples),
        )
        named_export = os.path.join(
            output_dir, f"{os.path.basename(os.path.normpath(output_dir))}.json"
        )
        if (
            os.path.isfile(named_export)
            and os.path.abspath(named_export) != os.path.abspath(evaluation_path)
        ):
            write_json_atomic(
                named_export, build_bird_predictions(output_records, all_examples)
            )
        print(f"BIRD format file dump into {evaluation_path}")
    elif dataset_name == "spider":
        evaluation_path = os.path.join(
            output_dir,
            f"pred_{dataset_mode}.sql",
        )
        write_lines_atomic(
            evaluation_path,
            build_spider_predictions(output_records, len(all_examples)),
        )
        print(f"Spider format file dump into {evaluation_path}")


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--dataset",
        required=True,
        choices=available_datasets(),
        help="dataset layout to load from --data_root",
    )
    parser.add_argument(
        "--data_root",
        required=True,
        help="root directory of the selected dataset layout",
    )
    parser.add_argument(
        "--output_dir",
        required=True,
        help="directory for output.jsonl, api_trace.jsonl, and evaluator inputs",
    )
    parser.add_argument("--refiner_max_attempts", type=int, default=DEFAULT_REFINER_MAX_ATTEMPTS,
                        help="Refiner rewrite attempt limit for ordinary runs (default: 2)")
    parser.add_argument("--start_pos", type=int, default=0)
    parser.add_argument("--use_gold_schema", action="store_true")
    parser.add_argument("--without_selector", action="store_true")
    parser.add_argument("--disable_aggregate_probe", dest="aggregate_probe", action="store_false",
                        help="Skip probes on zero or NULL scalar aggregates.")
    repair_flags = parser.add_mutually_exclusive_group()
    repair_flags.add_argument("--progressive_repair", dest="progressive_repair", action="store_true",
                              help="Probe and retry terminal SQL (enabled by default).")
    repair_flags.add_argument("--disable_progressive_repair", dest="progressive_repair", action="store_false",
                              help="Disable the terminal probe and continuation.")
    parser.set_defaults(progressive_repair=True)
    parser.add_argument(
        "--disable_pcsl",
        action="store_true",
        help="disable path-closure schema linking and the static join guard",
    )
    guard_flags = parser.add_mutually_exclusive_group()
    guard_flags.add_argument("--enable_guard", dest="disable_guard", action="store_false",
                             help="Validate joins with the static Guard in an ordinary PCSL run.")
    guard_flags.add_argument("--guard_only", action="store_true",
                             help="enable the static join guard without PCSL")
    guard_flags.add_argument(
        "--disable_guard",
        action="store_true",
        default=True,
        help="skip the join path guard while preserving the configured PCSL setting",
    )
    parser.add_argument(
        "--disable_mixed_null_retention", dest="preserve_mixed_nulls",
        action="store_false",
        help="Request an SQL rewrite for mixed NULL results.",
    )
    parser.add_argument(
        "--execution_timeout",
        dest="execution_timeout",
        type=float,
        default=30.0,
        help="candidate execution timeout in seconds",
    )
    parser.add_argument(
        "--execution_row_limit",
        dest="execution_row_limit",
        type=int,
        default=5,
        help="maximum result rows retained in execution traces",
    )
    parser.add_argument(
        "--max_tokens",
        dest="max_tokens",
        type=int,
        default=None,
        help="maximum output tokens for each LLM call",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="number of samples to process concurrently (default: 1)",
    )
    return parser


def main(argv=None) -> None:
    parser = build_argument_parser()
    args = parser.parse_args(argv)
    if args.refiner_max_attempts < 0:
        parser.error("--refiner_max_attempts must be non-negative")
    if args.execution_timeout <= 0:
        parser.error("--execution_timeout must be greater than 0")
    if args.execution_row_limit <= 0:
        parser.error("--execution_row_limit must be greater than 0")
    if args.workers <= 0:
        parser.error("--workers must be greater than 0")
    dataset = resolve_dataset(args.data_root, args.dataset)
    dataset.validate()

    if args.guard_only:
        args.disable_guard = False
    if not args.progressive_repair:
        args.aggregate_probe = False
    runtime_args = vars(args) | dataset.as_dict()
    for key, value in runtime_args.items():
        print(f"{key}: {value}")
    print(f"args:\n{json.dumps(runtime_args, indent=2, ensure_ascii=False)}")
    time.sleep(3)

    run_batch(
        dataset=dataset,
        output_dir=args.output_dir,
        start_pos=args.start_pos,
        use_gold_schema=args.use_gold_schema,
        without_selector=args.without_selector,
        execution_timeout=args.execution_timeout,
        execution_row_limit=args.execution_row_limit,
        max_tokens=args.max_tokens,
        enable_pcsl=not (args.disable_pcsl or args.guard_only),
        guard_only=args.guard_only,
        refiner_max_attempts=args.refiner_max_attempts,
        progressive_repair=args.progressive_repair,
        aggregate_probe=args.aggregate_probe,
        disable_guard=args.disable_guard,
        preserve_mixed_nulls=args.preserve_mixed_nulls,
        workers=args.workers,
    )


if __name__ == "__main__":
    main()
