"""Probe and repair terminal SQL errors, empty results and scalar aggregates."""
from __future__ import annotations

import json
import re
from collections.abc import Callable

import sqlparse

from core.aggregate_probe import informative_rows, supported_aggregate
from core.const import JOIN_PATH_GUARD_NAME, REPAIR_CONTINUATION_STAGE, REPAIR_PROBE_STAGE, SAGE_REFINER_NAME
from core.llm import EmptyLLMResponseError
from core.prompts import load_prompt
from core.utils import parse_sql_from_string, replace_multiple_spaces


def terminal_error(message: dict, max_repairs: int) -> str | None:
    if len(message.get("refinement_history", [])) < max_repairs:
        return None
    validation = message.get("final_validation") or {}
    failure = message.get("failure") or {}
    if message.get("status") == "success" and "empty_result" in validation.get("anomaly_codes", []):
        return "No rows returned."
    if message.get("status") == "failed" and failure.get("stage") in {JOIN_PATH_GUARD_NAME, SAGE_REFINER_NAME}:
        if failure.get("exception_class") == "StaticSQLValidationError" or validation.get("status") == "HARD_ERROR":
            return failure.get("message") or validation.get("sqlite_error") or "SQL validation failed."
    return None


def _query(reply: str) -> str:
    sql = parse_sql_from_string(reply)
    if sql.startswith("error:"):
        sql = reply.strip()
    if not re.match(r"(?:SELECT|WITH)\b", sql, re.IGNORECASE):
        return ""
    if "--" in sql or "/*" in sql:
        sql = sqlparse.format(sql, strip_comments=True)
    return replace_multiple_spaces(sql).strip()


def progressive_repair(message: dict, error: str, call: Callable, execute: Callable,
                       validate: Callable | None, *, aggregate_probe: bool = False) -> dict:
    """Validate both queries with the active Guard and return the terminal decision."""
    def check(sql: str) -> tuple[dict, dict | None]:
        if not sql:
            return {"sqlite_error": "No SELECT query was produced."}, None
        guard = validate(sql, message.get("schema_linking")).to_dict() if validate is not None else None
        if guard is not None and not guard["valid"]:
            return {"sqlite_error": " | ".join(i["message"] for i in guard["fatal_issues"])}, guard
        return execute(sql, message["db_id"]), guard

    previous = message.get('pred') or message.get('final_sql') or ''
    matches = '; '.join(message.get('matched_list') or [])
    # PCSL bridge paths are already part of the focused column descriptions.
    context = load_prompt("repair_context.md").format(
        query=message["query"], evidence=message.get("evidence") or "",
        schema=message.get("complete_desc_str") or message.get("desc_str") or "",
        primary_keys=message.get("pk_str") or "", foreign_keys=message.get("fk_str") or "",
        column_details=message.get("columns_details_str") or "", matched_values=matches, sql=previous, error=error,
    ).rstrip() + "\n\n"
    metadata = {k: message[k] for k in ("idx", "db_id", "query", "evidence") if k in message}
    trace = {}
    if aggregate_probe:
        trace = {"trigger": "zero_or_null_aggregate", "input_sql": previous,
                 "input_value": message["final_validation"]["data"][0][0]}
    try:
        probe = _query(call(
            context + "Find the smallest subquestion that tests the uncertain join or filter. "
            "Write one read-only SQLite SELECT to inspect relevant keys or stored values. "
            "Inspect plausible spellings, encodings or date formats where needed. "
            "Select up to three informative columns with LIMIT 5. Return the query in a ```sql block.",
            send_to=REPAIR_PROBE_STAGE, **metadata,
        ))
        observed, trace["probe_guard"] = check(probe)
        trace["probe_sql"] = probe
        if aggregate_probe and not informative_rows(observed):
            return {**trace, "decision": "inconclusive_probe"}
        rows = [[None if val is None else str(val)[:160] for val in row[:3]]
                for row in (observed.get("data") or [])[:5]]
        observed_text = observed.get("sqlite_error") or json.dumps(rows, ensure_ascii=False)
        observation = f"## Subquery\n\n```sql\n{probe}\n```\n\n## Subquery result\n\n{observed_text}\n\n"
        aggregate_hint = (
            "The original aggregate may be correct. Change it only if the observation identifies "
            "a concrete mismatch in the original filter, join, or stored representation. "
            "Keep the requested aggregation, output grain and all explicit conditions. "
            "If the observation is inconclusive, return the original SQL. "
        ) if aggregate_probe else ""
        candidate = _query(call(
            context + observation + aggregate_hint +
            "Answer the whole original question using the observation, the schema and the verified join paths. "
            "Retain every requested condition, including conditions that may yield an empty answer. "
            "Return one final SQLite SELECT in a ```sql block.", send_to=REPAIR_CONTINUATION_STAGE, **metadata,
        ))
    except EmptyLLMResponseError:
        return {**trace, "decision": "empty_model_response"}
    validation, guard = check(candidate)
    if validation.get("sqlite_error"):
        decision = "invalid"
    elif aggregate_probe and not supported_aggregate(candidate, validation):
        decision = "retained_aggregate"
    elif validation.get("data"):
        decision = "accepted"
    else:
        decision = "empty"
    return {**trace, "candidate_sql": candidate, "candidate_guard": guard,
            "candidate_execution": validation, "decision": decision}
