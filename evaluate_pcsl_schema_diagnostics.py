#!/usr/bin/env python3
"""Evaluate the offline PCSL schema diagnostics reported in paper Table 5.

Gold SQL is read only by this offline script. It is never added to a runtime
message or model prompt.
"""

from __future__ import annotations

import argparse
import csv
from collections import deque
from dataclasses import dataclass
from itertools import combinations
import json
from pathlib import Path
import sys
from typing import Iterable, Mapping, Sequence

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from core.schema_graph import DatabaseSchemaGraph, SchemaRegistry
from core.sql_join_guard import SQLJoinValidator


TABLE5_COLUMNS = (
    "table_recall_pct",
    "column_recall_pct",
    "compression_pct",
    "bridge_recall_pct",
    "missing_bridge",
    "wrong_join_columns",
)


@dataclass(frozen=True)
class GoldReferences:
    """Physical catalog references resolved from one Gold SQL query."""

    tables: frozenset[str]
    columns: frozenset[tuple[str, str]]
    join_edges: frozenset[tuple[str, str]]
    unresolved_columns: tuple[str, ...] = ()


@dataclass
class LoadedRun:
    """One output directory after checkpoint recovery and identity checks."""

    path: Path
    records: dict[int, dict]
    coverage: dict[str, object]
    variant: str

    @property
    def name(self) -> str:
        return self.path.name


def _canonical_pair(left: str, right: str) -> tuple[str, str]:
    return tuple(sorted((left, right), key=str.casefold))  # type: ignore[return-value]


def _binding_columns(
    validator: SQLJoinValidator,
    binding: object,
) -> set[tuple[str, str]]:
    physical_table = getattr(binding, "physical_table", None)
    if physical_table is not None:
        return {
            (physical_table, column)
            for column in validator.graph.columns[physical_table]
        }
    derived_scope = getattr(binding, "derived_scope", None)
    if derived_scope is None:
        return set()
    outputs = validator._scope_outputs(derived_scope)
    return {
        (origin.table, origin.column)
        for origins in outputs.values()
        for origin in origins
    }


def extract_gold_references(
    sql: str,
    graph: DatabaseSchemaGraph,
) -> GoldReferences:
    """Resolve Gold SQL tables, columns, and inter-table equality joins.

    The implementation intentionally reuses the scope-aware resolver used by
    the Join Path Guard so aliases, CTEs, and nested queries follow the same
    catalog binding rules as runtime validation.
    """

    try:
        statements = [
            statement
            for statement in sqlglot.parse(sql, read="sqlite")
            if statement is not None
        ]
    except (ParseError, ValueError) as exc:
        raise ValueError(f"Gold SQL parse error: {exc}") from exc
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("Gold SQL must contain exactly one read-only query")

    validator = SQLJoinValidator(graph)
    infos = validator._prepare_scopes(statements[0])
    unknown_tables = [
        issue.message for issue in validator._issues if issue.code == "unknown_table"
    ]
    if unknown_tables:
        raise ValueError("; ".join(unknown_tables))

    tables: set[str] = set()
    columns: set[tuple[str, str]] = set()
    join_edges: set[tuple[str, str]] = set()
    unresolved_columns: set[str] = set()

    for info in infos:
        expression = info.scope.expression
        for binding in info.bindings.values():
            physical_table = getattr(binding, "physical_table", None)
            if physical_table is not None:
                tables.add(physical_table)

        # A top-level SELECT * requires all columns from its source. Stars
        # nested inside COUNT(*) are not projections and are therefore ignored.
        for projection in getattr(expression, "selects", []):
            bindings: Iterable[object] = ()
            if isinstance(projection, exp.Star):
                bindings = info.bindings.values()
            elif isinstance(projection, exp.Column) and projection.is_star:
                binding = validator._find_binding(info, projection.table)
                bindings = (binding,) if binding is not None else ()
            for binding in bindings:
                columns.update(_binding_columns(validator, binding))

        for column in info.scope.columns:
            if column.is_star or not validator._belongs_to_scope(column, expression):
                continue
            status, origins = validator._resolve_column(info, column)
            if origins:
                # A derived alias may depend on several physical columns. All
                # of that lineage is required even when the alias is reported
                # as ambiguous across nested scopes.
                columns.update((origin.table, origin.column) for origin in origins)
            elif status not in {"known"}:
                unresolved_columns.add(f"{info.label}: {column.sql()} ({status})")

        for equality in expression.find_all(exp.EQ):
            if not validator._belongs_to_scope(equality, expression):
                continue
            if not (
                isinstance(equality.left, exp.Column)
                and isinstance(equality.right, exp.Column)
            ):
                continue
            _, left_origins = validator._resolve_column(info, equality.left)
            _, right_origins = validator._resolve_column(info, equality.right)
            for left in left_origins:
                for right in right_origins:
                    if left.table != right.table:
                        join_edges.add(_canonical_pair(left.table, right.table))

    return GoldReferences(
        tables=frozenset(tables),
        columns=frozenset(columns),
        join_edges=frozenset(join_edges),
        unresolved_columns=tuple(sorted(unresolved_columns)),
    )


def identify_gold_bridges(
    references: GoldReferences,
    terminal_tables: Sequence[str],
    graph: DatabaseSchemaGraph,
) -> frozenset[str]:
    """Find Gold-SQL internal tables connecting grounded PCSL terminals.

    A Gold bridge is a non-terminal Gold-SQL table lying on at least one
    shortest path, within the Gold query's own table-join graph, between two
    grounded terminal tables. Records with fewer than two Gold terminals do
    not contribute to the bridge-recall denominator.
    """

    terminals = {
        canonical
        for raw_table in terminal_tables
        if (canonical := graph.canonical_table(raw_table)) in references.tables
    }
    if len(terminals) < 2:
        return frozenset()

    adjacency = {table: set() for table in references.tables}
    for left, right in references.join_edges:
        if left in adjacency and right in adjacency:
            adjacency[left].add(right)
            adjacency[right].add(left)

    def distances(start: str) -> dict[str, int]:
        result = {start: 0}
        pending = deque([start])
        while pending:
            current = pending.popleft()
            for neighbor in adjacency[current]:
                if neighbor in result:
                    continue
                result[neighbor] = result[current] + 1
                pending.append(neighbor)
        return result

    bridges: set[str] = set()
    for left, right in combinations(sorted(terminals, key=str.casefold), 2):
        left_distance = distances(left)
        if right not in left_distance:
            continue
        right_distance = distances(right)
        shortest = left_distance[right]
        for table in references.tables - terminals:
            if (
                table in left_distance
                and table in right_distance
                and left_distance[table] + right_distance[table] == shortest
            ):
                bridges.add(table)
    return frozenset(bridges)


def _usable_checkpoint(record: Mapping[str, object]) -> bool:
    pred = record.get("pred")
    return (
        record.get("status") == "success"
        and not record.get("failure")
        and isinstance(pred, str)
        and bool(pred.strip())
    )


def _infer_variant(records: Mapping[int, Mapping[str, object]]) -> str:
    if records and all(record.get("pruned") is False for record in records.values()):
        return "full_schema"
    linkings = [
        record.get("schema_linking")
        for record in records.values()
        if isinstance(record.get("schema_linking"), Mapping)
    ]
    if linkings:
        statuses = {str(linking.get("status", "")) for linking in linkings}
        if statuses and statuses <= {"skipped_without_selector"}:
            return "full_schema"
        return "full_pcsl"
    return "without_pcsl"


def load_run(
    output_dir: Path,
    examples: Sequence[Mapping[str, object]],
    *,
    allow_incomplete: bool,
) -> LoadedRun:
    """Recover the latest useful checkpoint record for every dataset index."""

    output_dir = output_dir.expanduser().resolve()
    output_path = output_dir / "output.jsonl"
    if not output_path.is_file():
        raise ValueError(f"missing output.jsonl in {output_dir}")

    records_by_idx: dict[int, list[dict]] = {}
    malformed_lines: list[int] = []
    out_of_range: list[int] = []
    with output_path.open(encoding="utf-8") as file_obj:
        for line_number, line in enumerate(file_obj, start=1):
            payload = line.strip()
            if not payload:
                continue
            try:
                record = json.loads(payload)
            except json.JSONDecodeError:
                malformed_lines.append(line_number)
                continue
            if not isinstance(record, dict):
                malformed_lines.append(line_number)
                continue
            idx = record.get("idx")
            if not isinstance(idx, int) or isinstance(idx, bool):
                malformed_lines.append(line_number)
                continue
            if not 0 <= idx < len(examples):
                out_of_range.append(idx)
                continue
            records_by_idx.setdefault(idx, []).append(record)

    selected: dict[int, dict] = {}
    for idx, attempts in records_by_idx.items():
        useful = [record for record in attempts if _usable_checkpoint(record)]
        selected[idx] = useful[-1] if useful else attempts[-1]

    missing = sorted(set(range(len(examples))) - set(selected))
    duplicates = sorted(
        idx for idx, attempts in records_by_idx.items() if len(attempts) > 1
    )
    if missing and not allow_incomplete:
        preview = ", ".join(map(str, missing[:10]))
        suffix = " ..." if len(missing) > 10 else ""
        raise ValueError(
            f"{output_dir} is missing {len(missing)} dataset record(s): "
            f"{preview}{suffix}; pass --allow-incomplete only for diagnostics"
        )

    identity_mismatches: list[int] = []
    for idx, record in selected.items():
        example = examples[idx]
        if record.get("db_id") != example.get("db_id"):
            identity_mismatches.append(idx)
            continue
        record_question = record.get("query")
        gold_question = example.get("question")
        if isinstance(record_question, str) and record_question != gold_question:
            identity_mismatches.append(idx)
    if identity_mismatches:
        raise ValueError(
            f"{output_dir} has dataset identity mismatches at indices "
            + ", ".join(map(str, identity_mismatches[:10]))
        )

    coverage = {
        "expected_records": len(examples),
        "selected_records": len(selected),
        "usable_records": sum(
            _usable_checkpoint(record) for record in selected.values()
        ),
        "missing_indices": missing,
        "duplicate_indices": duplicates,
        "malformed_lines": malformed_lines,
        "out_of_range_indices": sorted(set(out_of_range)),
    }
    return LoadedRun(
        path=output_dir,
        records=selected,
        coverage=coverage,
        variant=_infer_variant(selected),
    )


def effective_schema(
    record: Mapping[str, object],
    graph: DatabaseSchemaGraph,
) -> tuple[dict[str, set[str]], list[str]]:
    """Return the schema actually exposed to generation for one record."""

    if record.get("pruned") is False:
        return (
            {table: set(graph.columns[table]) for table in graph.tables},
            [],
        )

    linking = record.get("schema_linking")
    raw_schema: object = None
    if isinstance(linking, Mapping):
        raw_schema = linking.get("path_closed_schema")
    if not isinstance(raw_schema, Mapping):
        raw_schema = record.get("extracted_schema")
    if not isinstance(raw_schema, Mapping):
        raw_schema = {}
    normalized, invalid = graph.normalize_schema(raw_schema)
    return {table: set(columns) for table, columns in normalized.items()}, invalid


def _initial_candidate(record: Mapping[str, object]) -> str | None:
    history = record.get("join_validation_history")
    if isinstance(history, list) and history:
        first = history[0]
        if isinstance(first, Mapping):
            sql = first.get("sql")
            if isinstance(sql, str) and sql.strip():
                return sql
    for key in ("refiner_input_sql", "final_sql", "pred"):
        sql = record.get(key)
        if isinstance(sql, str) and sql.strip():
            return sql
    return None


def _percentage(numerator: int, denominator: int) -> float | None:
    return 100.0 * numerator / denominator if denominator else None


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _reference_linking(
    reference_run: LoadedRun | None,
    idx: int,
) -> Mapping[str, object] | None:
    if reference_run is None:
        return None
    record = reference_run.records.get(idx)
    if record is None:
        return None
    linking = record.get("schema_linking")
    return linking if isinstance(linking, Mapping) else None


def analyze_run(
    run: LoadedRun,
    examples: Sequence[Mapping[str, object]],
    registry: SchemaRegistry,
    gold_references: Sequence[GoldReferences],
    reference_run: LoadedRun | None,
    *,
    aggregation: str,
) -> dict[str, object]:
    totals = {
        "table_hits": 0,
        "gold_tables": 0,
        "column_hits": 0,
        "gold_columns": 0,
        "selected_columns": 0,
        "catalog_columns": 0,
        "bridge_hits": 0,
        "gold_bridges": 0,
    }
    macro = {
        "table_recall": [],
        "column_recall": [],
        "compression": [],
        "bridge_recall": [],
    }
    missing_bridge = 0
    invalid_selected_identifiers = 0
    missing_records = 0
    bridge_reference_records = 0
    wrong_join_columns = 0
    records_with_wrong_join_columns = 0
    wrong_join_checks = 0
    candidate_parse_errors = 0
    missing_initial_candidates = 0

    for idx, example in enumerate(examples):
        record = run.records.get(idx)
        if record is None:
            missing_records += 1
            continue
        graph = registry.get(str(example["db_id"]))
        references = gold_references[idx]
        selected_schema, invalid = effective_schema(record, graph)
        invalid_selected_identifiers += len(invalid)
        selected_tables = set(selected_schema)
        selected_columns = {
            (table, column)
            for table, columns in selected_schema.items()
            for column in columns
        }

        table_hits = len(references.tables & selected_tables)
        column_hits = len(references.columns & selected_columns)
        catalog_column_count = sum(len(graph.columns[table]) for table in graph.tables)
        totals["table_hits"] += table_hits
        totals["gold_tables"] += len(references.tables)
        totals["column_hits"] += column_hits
        totals["gold_columns"] += len(references.columns)
        totals["selected_columns"] += len(selected_columns)
        totals["catalog_columns"] += catalog_column_count
        macro["table_recall"].append(
            table_hits / len(references.tables) if references.tables else 1.0
        )
        macro["column_recall"].append(
            column_hits / len(references.columns) if references.columns else 1.0
        )
        macro["compression"].append(
            1.0 - len(selected_columns) / catalog_column_count
            if catalog_column_count
            else 0.0
        )

        reference_linking = _reference_linking(reference_run, idx)
        if reference_linking is not None:
            bridge_reference_records += 1
            terminal_tables = reference_linking.get("terminal_tables")
            if not isinstance(terminal_tables, list):
                terminal_tables = []
            gold_bridges = identify_gold_bridges(
                references,
                [str(table) for table in terminal_tables],
                graph,
            )
            bridge_hits = len(gold_bridges & selected_tables)
            bridge_misses = len(gold_bridges - selected_tables)
            totals["bridge_hits"] += bridge_hits
            totals["gold_bridges"] += len(gold_bridges)
            missing_bridge += bridge_misses
            if gold_bridges:
                macro["bridge_recall"].append(bridge_hits / len(gold_bridges))

            candidate = _initial_candidate(record)
            if candidate is None:
                missing_initial_candidates += 1
            else:
                wrong_join_checks += 1
                validation = SQLJoinValidator(graph).validate(
                    candidate,
                    reference_linking,
                )
                issue_count = sum(
                    issue.code == "wrong_join_columns" for issue in validation.issues
                )
                wrong_join_columns += issue_count
                records_with_wrong_join_columns += bool(issue_count)
                candidate_parse_errors += any(
                    issue.code == "parse_error" for issue in validation.issues
                )

    micro = {
        "table_recall_pct": _percentage(totals["table_hits"], totals["gold_tables"]),
        "column_recall_pct": _percentage(totals["column_hits"], totals["gold_columns"]),
        "compression_pct": (
            100.0 * (1.0 - totals["selected_columns"] / totals["catalog_columns"])
            if totals["catalog_columns"]
            else None
        ),
        "bridge_recall_pct": _percentage(totals["bridge_hits"], totals["gold_bridges"]),
    }
    macro_result = {
        "table_recall_pct": (
            100.0 * value
            if (value := _mean(macro["table_recall"])) is not None
            else None
        ),
        "column_recall_pct": (
            100.0 * value
            if (value := _mean(macro["column_recall"])) is not None
            else None
        ),
        "compression_pct": (
            100.0 * value
            if (value := _mean(macro["compression"])) is not None
            else None
        ),
        "bridge_recall_pct": (
            100.0 * value
            if (value := _mean(macro["bridge_recall"])) is not None
            else None
        ),
    }
    selected_aggregation = micro if aggregation == "micro" else macro_result
    comparable_join_metrics = reference_run is not None and wrong_join_checks > 0
    table5 = dict(selected_aggregation)
    table5.update(
        {
            "missing_bridge": missing_bridge if reference_run is not None else None,
            "wrong_join_columns": (
                wrong_join_columns if comparable_join_metrics else None
            ),
        }
    )
    return {
        "run_name": run.name,
        "run_path": str(run.path),
        "variant": run.variant,
        "aggregation": aggregation,
        "table5": table5,
        "micro": micro,
        "macro": macro_result,
        "raw_counts": totals
        | {
            "missing_bridge": missing_bridge,
            "wrong_join_columns": wrong_join_columns,
            "records_with_wrong_join_columns": records_with_wrong_join_columns,
        },
        "coverage": run.coverage,
        "diagnostics": {
            "records_missing_from_analysis": missing_records,
            "invalid_selected_identifiers": invalid_selected_identifiers,
            "bridge_reference_records": bridge_reference_records,
            "records_with_gold_bridges": len(macro["bridge_recall"]),
            "wrong_join_checks": wrong_join_checks,
            "missing_initial_candidates": missing_initial_candidates,
            "candidate_parse_errors": candidate_parse_errors,
        },
    }


def derived_full_schema_result(
    examples: Sequence[Mapping[str, object]],
    registry: SchemaRegistry,
    gold_references: Sequence[GoldReferences],
    reference_run: LoadedRun | None,
    *,
    aggregation: str,
) -> dict[str, object]:
    catalog_columns = sum(
        sum(
            len(columns)
            for columns in registry.get(str(example["db_id"])).columns.values()
        )
        for example in examples
    )
    gold_tables = sum(len(references.tables) for references in gold_references)
    gold_columns = sum(len(references.columns) for references in gold_references)
    gold_bridges = 0
    records_with_gold_bridges = 0
    if reference_run is not None:
        for idx, example in enumerate(examples):
            linking = _reference_linking(reference_run, idx)
            if linking is None:
                continue
            terminals = linking.get("terminal_tables")
            if not isinstance(terminals, list):
                terminals = []
            bridges = identify_gold_bridges(
                gold_references[idx],
                [str(table) for table in terminals],
                registry.get(str(example["db_id"])),
            )
            gold_bridges += len(bridges)
            records_with_gold_bridges += bool(bridges)

    bridge_recall = 100.0 if reference_run is not None and gold_bridges else None
    metrics = {
        "table_recall_pct": 100.0,
        "column_recall_pct": 100.0,
        "compression_pct": 0.0,
        "bridge_recall_pct": bridge_recall,
    }
    return {
        "run_name": "Full Schema (derived schema-only)",
        "run_path": None,
        "variant": "full_schema_derived",
        "aggregation": aggregation,
        "table5": metrics
        | {
            "missing_bridge": 0 if reference_run is not None else None,
            "wrong_join_columns": None,
        },
        "micro": metrics,
        "macro": metrics,
        "raw_counts": {
            "table_hits": gold_tables,
            "gold_tables": gold_tables,
            "column_hits": gold_columns,
            "gold_columns": gold_columns,
            "selected_columns": catalog_columns,
            "catalog_columns": catalog_columns,
            "bridge_hits": gold_bridges,
            "gold_bridges": gold_bridges,
            "missing_bridge": 0 if reference_run is not None else None,
            "wrong_join_columns": None,
            "records_with_wrong_join_columns": None,
        },
        "coverage": {
            "expected_records": len(examples),
            "selected_records": len(examples),
            "derived": True,
        },
        "diagnostics": {
            "records_with_gold_bridges": records_with_gold_bridges,
            "wrong_join_columns_note": (
                "Requires an actual --without_selector generation run."
            ),
        },
    }


def _variant_label(variant: str) -> str:
    return {
        "full_schema": "Full Schema",
        "full_schema_derived": "Full Schema (derived)",
        "without_pcsl": "w/o PCSL",
        "full_pcsl": "Full PCSL",
    }.get(variant, variant)


def _format_metric(value: object, *, percentage: bool) -> str:
    if value is None:
        return "N/A"
    if percentage:
        return f"{float(value):.2f}"
    return str(int(value))


def print_table(results: Sequence[Mapping[str, object]]) -> None:
    headers = (
        "Variant",
        "Table Rec.",
        "Column Rec.",
        "Compression",
        "Bridge Rec.",
        "Missing Bridge",
        "Wrong Join Cols.",
    )
    variant_counts: dict[str, int] = {}
    for result in results:
        variant = str(result["variant"])
        variant_counts[variant] = variant_counts.get(variant, 0) + 1

    rows: list[list[str]] = []
    for result in results:
        variant = str(result["variant"])
        label = _variant_label(variant)
        if variant_counts[variant] > 1:
            label += f" [{result['run_name']}]"
        metrics = result["table5"]
        assert isinstance(metrics, Mapping)
        rows.append(
            [
                label,
                _format_metric(metrics.get("table_recall_pct"), percentage=True),
                _format_metric(metrics.get("column_recall_pct"), percentage=True),
                _format_metric(metrics.get("compression_pct"), percentage=True),
                _format_metric(metrics.get("bridge_recall_pct"), percentage=True),
                _format_metric(metrics.get("missing_bridge"), percentage=False),
                _format_metric(metrics.get("wrong_join_columns"), percentage=False),
            ]
        )
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        for index in range(len(headers))
    ]
    print(
        "  ".join(header.ljust(widths[index]) for index, header in enumerate(headers))
    )
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))


def _write_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _write_csv_atomic(path: Path, results: Sequence[Mapping[str, object]]) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    fieldnames = ["run_name", "run_path", "variant", "aggregation", *TABLE5_COLUMNS]
    with temporary.open("w", encoding="utf-8", newline="") as file_obj:
        writer = csv.DictWriter(file_obj, fieldnames=fieldnames)
        writer.writeheader()
        for result in results:
            metrics = result["table5"]
            assert isinstance(metrics, Mapping)
            writer.writerow(
                {
                    "run_name": result["run_name"],
                    "run_path": result["run_path"],
                    "variant": result["variant"],
                    "aggregation": result["aggregation"],
                    **{column: metrics.get(column) for column in TABLE5_COLUMNS},
                }
            )
    temporary.replace(path)


def build_argument_parser() -> argparse.ArgumentParser:
    project_root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description=(
            "Compute the offline schema and join diagnostics used by paper Table 5."
        )
    )
    parser.add_argument(
        "output_dirs",
        nargs="+",
        type=Path,
        help="one or more run directories under outputs/, each containing output.jsonl",
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        default=project_root / "datasets" / "bird" / "dev",
        help="BIRD split directory containing dev.json, dev_tables.json, and dev_databases",
    )
    parser.add_argument(
        "--pcsl-reference",
        type=Path,
        help=(
            "complete PCSL run supplying grounded terminal tables and verified paths; "
            "auto-detected from the input runs when omitted"
        ),
    )
    parser.add_argument(
        "--aggregation",
        choices=("micro", "macro"),
        default="micro",
        help="aggregation copied into the Table 5 view (both are retained in JSON)",
    )
    parser.add_argument(
        "--include-derived-full-schema",
        action="store_true",
        help=(
            "add deterministic schema-only Full Schema values; Wrong Join Columns "
            "remains N/A until an actual no-Selector run is supplied"
        ),
    )
    parser.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="analyze incomplete checkpoints while reporting the missing indices",
    )
    parser.add_argument(
        "--json-output", type=Path, help="optional combined JSON report"
    )
    parser.add_argument("--csv-output", type=Path, help="optional Table 5 CSV report")
    return parser


def _load_examples(data_root: Path) -> tuple[list[dict], SchemaRegistry]:
    data_root = data_root.expanduser().resolve()
    examples_path = data_root / "dev.json"
    tables_path = data_root / "dev_tables.json"
    databases_path = data_root / "dev_databases"
    missing = [
        str(path)
        for path in (examples_path, tables_path, databases_path)
        if not path.exists()
    ]
    if missing:
        raise ValueError("missing BIRD data path(s): " + ", ".join(missing))
    examples = json.loads(examples_path.read_text(encoding="utf-8"))
    if not isinstance(examples, list):
        raise ValueError(f"expected a JSON list in {examples_path}")
    return examples, SchemaRegistry(str(tables_path), str(databases_path))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)
    try:
        examples, registry = _load_examples(args.data_root)
        runs = [
            load_run(path, examples, allow_incomplete=args.allow_incomplete)
            for path in args.output_dirs
        ]
        if args.pcsl_reference is not None:
            reference_run = load_run(
                args.pcsl_reference,
                examples,
                allow_incomplete=args.allow_incomplete,
            )
            if reference_run.variant != "full_pcsl":
                raise ValueError(
                    "--pcsl-reference must contain schema_linking records from a "
                    "complete PCSL run"
                )
        else:
            reference_run = next(
                (run for run in runs if run.variant == "full_pcsl"),
                None,
            )

        gold_references: list[GoldReferences] = []
        gold_parse_errors: list[dict[str, object]] = []
        for idx, example in enumerate(examples):
            try:
                gold_references.append(
                    extract_gold_references(
                        str(example["SQL"]),
                        registry.get(str(example["db_id"])),
                    )
                )
            except (KeyError, ValueError) as exc:
                gold_parse_errors.append({"idx": idx, "error": str(exc)})
        if gold_parse_errors:
            preview = "; ".join(
                f"idx={item['idx']}: {item['error']}" for item in gold_parse_errors[:5]
            )
            raise ValueError(
                f"failed to resolve {len(gold_parse_errors)} Gold SQL record(s): "
                + preview
            )

        results = [
            analyze_run(
                run,
                examples,
                registry,
                gold_references,
                reference_run,
                aggregation=args.aggregation,
            )
            for run in runs
        ]
        if args.include_derived_full_schema:
            results.insert(
                0,
                derived_full_schema_result(
                    examples,
                    registry,
                    gold_references,
                    reference_run,
                    aggregation=args.aggregation,
                ),
            )

        protocol = {
            "dataset": "BIRD development",
            "dataset_records": len(examples),
            "aggregation": args.aggregation,
            "table_recall": "Gold physical tables retained in effective schema.",
            "column_recall": "Gold physical column lineage retained in effective schema.",
            "compression": "1 - effective selected catalog columns / full catalog columns.",
            "gold_bridge": (
                "Non-terminal Gold-SQL table on a shortest Gold join-graph path "
                "between two grounded PCSL terminals."
            ),
            "missing_bridge": "Gold bridge instances absent from effective schema.",
            "wrong_join_columns": (
                "wrong_join_columns issues detected by the Join Path Guard on each "
                "initial SQL candidate using the PCSL reference closure."
            ),
            "pcsl_reference": (
                str(reference_run.path) if reference_run is not None else None
            ),
            "gold_sql_scope": "offline evaluation only",
        }
        payload = {
            "protocol": protocol,
            "gold_diagnostics": {
                "records": len(gold_references),
                "unresolved_columns": sum(
                    len(references.unresolved_columns) for references in gold_references
                ),
            },
            "runs": results,
        }

        print(f"Aggregation: {args.aggregation}")
        print(
            "PCSL reference: "
            + (str(reference_run.path) if reference_run is not None else "N/A")
        )
        print_table(results)
        if reference_run is None:
            print(
                "Warning: Bridge Recall, Missing Bridge, and Wrong Join Columns "
                "require --pcsl-reference or a Full PCSL input run.",
                file=sys.stderr,
            )
        if args.json_output is not None:
            _write_json_atomic(args.json_output, payload)
            print(f"JSON report: {args.json_output.expanduser().resolve()}")
        if args.csv_output is not None:
            _write_csv_atomic(args.csv_output, results)
            print(f"CSV report: {args.csv_output.expanduser().resolve()}")
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
