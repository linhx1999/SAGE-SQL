"""Conservative deterministic NULL controls and bounded read-only auditing."""
from __future__ import annotations

from pathlib import Path
import math
import sqlite3
import time
from typing import Any, Sequence

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError


def _select(sql: str) -> exp.Select | None:
    try:
        statements = sqlglot.parse(sql, read="sqlite")
    except (ParseError, TokenError):
        return None
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return None
    return statements[0]


def deterministic_not_null_repair(sql: str, rows: Sequence[Sequence[Any]]) -> dict[str, Any]:
    """Filter observed NULL outputs for simple SELECTs with unambiguous origins.

    No gold, database metadata or model output participates in target selection.
    Only physical tables and inner/cross joins are supported. Outer joins,
    aggregates, subqueries/CTEs, DISTINCT and computed projections are
    deliberately inapplicable. Original SQL is retained.
    """
    result: dict[str, Any] = {"sql": sql, "applicable": False, "reason": "", "target_columns": []}
    def retain(reason: str) -> dict[str, Any]:
        result["reason"] = reason
        return result

    tree = _select(sql)
    if tree is None:
        return retain("not_a_single_select")
    if any(tree.args.get(key) for key in ("with_", "group", "having", "qualify", "distinct", "into")):
        return retain("unsupported_query_structure")
    if any(tree.find_all(exp.Subquery)) or len(list(tree.find_all(exp.Select))) != 1:
        return retain("nested_query")
    if any(tree.find_all(exp.AggFunc)) or any(tree.find_all(exp.Window)):
        return retain("aggregate_or_window")
    source = tree.args.get("from_")
    if source is None or not isinstance(source.this, exp.Table):
        return retain("not_a_physical_table")
    tables = [source.this]
    for join in tree.args.get("joins") or []:
        if (join.args.get("side") or "").upper() or (join.args.get("kind") or "").upper() not in {"", "INNER", "CROSS"} or join.args.get("method"):
            return retain("unsupported_join_type")
        if not isinstance(join.this, exp.Table):
            return retain("not_a_physical_table")
        tables.append(join.this)
    if len(list(tree.find_all(exp.Table))) != len(tables):
        return retain("unresolved_table_scope")
    if any(not isinstance(table.this, exp.Identifier) for table in tables):
        return retain("not_a_physical_table")
    aliases = [table.alias_or_name.casefold() for table in tables]
    if len(set(aliases)) != len(aliases):
        return retain("ambiguous_table_alias")
    projections = [item.this if isinstance(item, exp.Alias) else item for item in tree.expressions]
    if not projections or any(not isinstance(item, exp.Column) or item.is_star for item in projections):
        return retain("unsupported_projection")
    if any((len(tables) > 1 and not item.table) or (item.table and item.table.casefold() not in aliases) for item in projections):
        return retain("unresolved_projection_qualifier")
    if not rows or any(len(row) != len(projections) for row in rows):
        return retain("missing_or_mismatched_rows")
    targets = [item for index, item in enumerate(projections) if any(row[index] is None for row in rows)]
    if not targets:
        return retain("no_observed_null")
    seen = set()
    for column in targets:
        rendered = column.sql(dialect="sqlite")
        if rendered in seen:
            continue
        seen.add(rendered)
        predicate = exp.Not(this=exp.Is(this=column.copy(), expression=exp.Null()))
        tree = tree.where(predicate, append=True, copy=False)
        result["target_columns"].append(rendered)
    result.update(sql=tree.sql(dialect="sqlite"), applicable=True, reason="filtered_observed_null_columns")
    return result


def scan_null_results(db_path: str | Path, sql: str, timeout: float = 30.0, sample_limit: int = 5) -> dict[str, Any]:
    """Stream the full result without retaining it; return partial scans explicitly.

    The SQLite connection is read-only and query_only, with a deadline progress
    handler. Timeout/error results never assert absence of NULL in the full set.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")
    if type(sample_limit) is not int or sample_limit <= 0:
        raise ValueError("sample_limit must be a positive integer")
    result: dict[str, Any] = {
        "status": "error", "complete": False, "rows_scanned": 0,
        "sample_rows": [], "sample_has_null": False, "sample_has_non_null": False,
        "full_has_null": None, "full_has_non_null": None,
        "sample_mixed_null": False, "full_mixed_null": None,
        "missed_mixed_null": None, "error": "", "elapsed_seconds": 0.0,
    }
    # Accept set operations for auditing, but reject non-query statements before
    # connection creation. Read-only SQLite remains the independent boundary.
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
        if len(parsed) != 1 or not isinstance(parsed[0], (exp.Select, exp.SetOperation)) or any(parsed[0].find_all(exp.Into)):
            result["error"] = "only a single read-only query is supported"
            return result
    except (ParseError, TokenError) as exc:
        result["error"] = str(exc)
        return result
    started = time.monotonic()
    deadline = started + timeout
    connection = None
    has_null = has_non_null = False
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=timeout)
        connection.execute("PRAGMA query_only = ON")
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        cursor = connection.execute(sql)
        for row in cursor:
            if time.monotonic() >= deadline:
                raise TimeoutError("full-result scan deadline exceeded")
            result["rows_scanned"] += 1
            row_null = any(value is None for value in row)
            row_non_null = any(value is not None for value in row)
            has_null |= row_null
            has_non_null |= row_non_null
            if len(result["sample_rows"]) < sample_limit:
                # BLOBs need a stable JSON representation in offline artifacts.
                result["sample_rows"].append([{"blob_hex": value.hex()} if isinstance(value, bytes) else value for value in row])
                result["sample_has_null"] |= row_null
                result["sample_has_non_null"] |= row_non_null
        result.update(status="complete", complete=True, full_has_null=has_null, full_has_non_null=has_non_null)
        # Match the Refiner's multi-row mixed-NULL route rather than counting
        # one aggregate row containing NULL as a mixed-NULL branch.
        result["full_mixed_null"] = result["rows_scanned"] > 1 and has_null and has_non_null
    except (sqlite3.Error, TimeoutError) as exc:
        result["status"] = "timeout" if isinstance(exc, TimeoutError) or time.monotonic() >= deadline else "error"
        result["error"] = str(exc)
    finally:
        if connection is not None:
            connection.close()
        result["elapsed_seconds"] = time.monotonic() - started
    result["sample_mixed_null"] = len(result["sample_rows"]) > 1 and result["sample_has_null"] and result["sample_has_non_null"]
    if result["complete"]:
        result["missed_mixed_null"] = result["full_mixed_null"] and not result["sample_mixed_null"]
    return result
