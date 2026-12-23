"""Determine when a scalar aggregate can benefit from a diagnostic query."""
from __future__ import annotations

import math

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError


def is_filtered_aggregate(sql: str) -> bool:
    try:
        query = parse_one(sql, read="sqlite")
    except (SqlglotError, ValueError, RecursionError):
        return False
    if not isinstance(query, exp.Select) or len(query.expressions) != 1 or query.args.get("group"):
        return False
    output = query.expressions[0]
    aggregates = [
        aggregate for aggregate in output.find_all(exp.AggFunc)
        if aggregate.find_ancestor(exp.Select) is query and aggregate.find_ancestor(exp.Window) is None
    ]
    if not aggregates:
        return False
    conditional = any(aggregate.find(exp.Predicate, exp.Case, exp.If) is not None for aggregate in aggregates)
    return bool(query.args.get("where") or query.args.get("joins") or conditional or output.find(exp.Filter))


def _single_value(trace: dict) -> tuple[bool, object]:
    rows = trace.get("data") or []
    if trace.get("has_more_rows") or len(rows) != 1:
        return False, None
    row = rows[0]
    if not isinstance(row, (list, tuple)) or len(row) != 1:
        return False, None
    return True, row[0]


def needs_aggregate_probe(message: dict) -> bool:
    validation = message.get("final_validation") or {}
    if message.get("status") != "success" or not validation.get("executable"):
        return False
    scalar, value = _single_value(validation)
    if not scalar or (value is not None and value != 0):
        return False
    return is_filtered_aggregate(message.get("pred") or "")


def informative_rows(trace: dict) -> bool:
    scalar, value = _single_value(trace)
    if scalar and (value is None or value == 0):
        return False
    return not trace.get("sqlite_error") and any(
        value is not None and value != "" for row in trace.get("data") or [] for value in row
    )


def supported_aggregate(sql: str, execution: dict) -> bool:
    scalar, value = _single_value(execution)
    return (scalar and isinstance(value, (int, float)) and math.isfinite(value)
            and value != 0 and is_filtered_aggregate(sql))
