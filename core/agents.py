# -*- coding: utf-8 -*-
from __future__ import annotations

import abc
import sqlite3
from pathlib import Path

from func_timeout import FunctionTimedOut, func_timeout

from core.const import (
    DEFAULT_REFINER_MAX_ATTEMPTS,
    JOIN_PATH_GUARD_NAME,
    SAGE_DRIVEN_DECOMPOSER_NAME,
    SAGE_REFINER_NAME,
    SYSTEM_NAME,
    empty_subquery_template,
    refiner_template,
)
from core.utils import add_prefix, extract_sql, extract_world_info


LLM_API_FUC = None
try:
    from core import api

    LLM_API_FUC = api.safe_call_llm
    print("Use func from core.api in agents.py")
except Exception:
    from core import llm

    LLM_API_FUC = llm.safe_call_llm
    print("Use func from core.llm in agents.py")


VALID = "VALID"
SOFT_ANOMALY = "SOFT_ANOMALY"
HARD_ERROR = "HARD_ERROR"


class BaseAgent(metaclass=abc.ABCMeta):
    @abc.abstractmethod
    def talk(self, message: dict):
        pass


class SAGE_Refiner(BaseAgent):
    """Execute and refine SQL using query execution feedback."""

    name = SAGE_REFINER_NAME
    description = "Execute SQL and perform validation"

    def __init__(
        self,
        data_path: str,
        dataset_name: str,
        execution_timeout: float = 30.0,
        execution_row_limit: int = 5,
        enable_guard: bool = False,
        preserve_mixed_nulls: bool = True,
        schema_registry=None,
        refiner_max_attempts: int = DEFAULT_REFINER_MAX_ATTEMPTS,
        aggregate_probe: bool = True,
    ):
        self.data_path = data_path
        self.dataset_name = dataset_name
        self.execution_timeout = execution_timeout
        self.execution_row_limit = execution_row_limit
        self.enable_guard = enable_guard
        self.preserve_mixed_nulls = preserve_mixed_nulls
        self.aggregate_probe = aggregate_probe
        self.schema_registry = schema_registry
        self.refiner_max_attempts = refiner_max_attempts
        self._message: dict = {}

    def run_sql(self, sql: str, db_id: str) -> dict:
        db_path = f"{self.data_path}/{db_id}/{db_id}.sqlite"
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            connection.text_factory = lambda value: value.decode(errors="ignore")
            connection.execute("PRAGMA query_only = ON")
            cursor = connection.cursor()
            cursor.execute(sql)
            rows = cursor.fetchmany(self.execution_row_limit + 1)
            return {
                "data": rows[: self.execution_row_limit],
                "has_more_rows": len(rows) > self.execution_row_limit,
                "output_arity": len(cursor.description or ()),
            }

    def _execute_sql(self, sql: str, db_id: str) -> dict:
        try:
            result = func_timeout(
                self.execution_timeout,
                self.run_sql,
                args=(sql, db_id),
            )
            return {
                "sql": str(sql),
                "data": result["data"],
                "has_more_rows": result["has_more_rows"],
                "output_arity": result["output_arity"],
                "sqlite_error": "",
                "exception_class": "",
            }
        except FunctionTimedOut as error:
            return {
                "sql": str(sql),
                "sqlite_error": str(error.args),
                "exception_class": type(error).__name__,
            }
        except sqlite3.Error as error:
            return {
                "sql": str(sql),
                "sqlite_error": " ".join(error.args),
                "exception_class": str(error.__class__),
            }
        except Exception as error:
            return {
                "sql": str(sql),
                "sqlite_error": str(error.args),
                "exception_class": type(error).__name__,
            }

    @staticmethod
    def _assessment(trace: dict) -> dict:
        if "data" not in trace:
            code = (
                "timeout"
                if trace.get("exception_class") == "FunctionTimedOut"
                else "execution_error"
            )
            return {
                **trace,
                "status": HARD_ERROR,
                "executable": False,
                "anomaly_codes": [code],
            }

        data = trace.get("data") or []
        anomaly_codes: list[str] = []
        if not data:
            anomaly_codes.append("empty_result")
        else:
            values = [value for row in data for value in row]
            if values and all(value is None for value in values):
                anomaly_codes.append("all_null_result")
            elif len(data) > 1 and any(value is None for value in values):
                anomaly_codes.append("partial_null")
        return {
            **trace,
            "status": SOFT_ANOMALY if anomaly_codes else VALID,
            "executable": True,
            "anomaly_codes": anomaly_codes,
        }

    @staticmethod
    def _matched_content(message: dict) -> str:
        matched = message.get("matched_list") or []
        if matched:
            return "; ".join(matched)
        return "No matched values."

    def _refine(
        self,
        query: str,
        evidence: str,
        schema_info: str,
        complete_schema: str,
        pk_info: str,
        column_details: str,
        fk_info: str,
        error_info: dict,
        matched_content: str,
    ) -> str:
        sql_arg = add_prefix(error_info.get("sql"))
        sqlite_error = error_info.get("sqlite_error") or ""
        exception_class = error_info.get("exception_class") or ""
        if "no such column" in sqlite_error.lower():
            sqlite_error += (
                " (Check whether the column is selected from the correct table "
                "and whether its name needs backticks.)"
            )
            description = complete_schema
        elif "no data selected" in sqlite_error.lower() and sql_arg.upper().count("SELECT") > 1:
            prompt = empty_subquery_template.format(
                query=query,
                evidence=evidence,
                desc_str=schema_info,
                pk_str=pk_info,
                detailed_str=column_details,
                fk_str=fk_info,
                sql=sql_arg,
                sqlite_error=sqlite_error,
                matched_content=matched_content,
                exception_class=exception_class,
            )
            reply = LLM_API_FUC(prompt, **extract_world_info(self._message))
            return extract_sql(reply)
        else:
            if "None value existed" in sqlite_error:
                sqlite_error += ", you can add `IS NOT NULL` in SQL"
            elif "syntax error" in sqlite_error.lower():
                sqlite_error += " (Find the syntax error and make only necessary changes.)"
            elif "no such function" in sqlite_error.lower():
                sqlite_error += " (Use a function supported by SQLite.)"
            description = schema_info

        prompt = refiner_template.format(
            query=query,
            evidence=evidence,
            desc_str=description,
            pk_str=pk_info,
            detailed_str=column_details,
            fk_str=fk_info,
            sql=sql_arg,
            sqlite_error=sqlite_error,
            exception_class=exception_class,
        )
        reply = LLM_API_FUC(prompt, **extract_world_info(self._message))
        return extract_sql(reply)

    def _set_success(self, message: dict, sql: str, assessment: dict) -> None:
        message.pop("static_validation_error", None)
        message.pop("failure", None)
        message["pred"] = sql
        message["status"] = "success"
        message["final_validation"] = assessment
        message["refiner_fixed"] = (
            sql.strip() != (message.get("refiner_input_sql") or "").strip()
        )
        message["fixed"] = bool(message.get("fixed")) or bool(
            message.get("refiner_fixed")
        )
        message["send_to"] = SYSTEM_NAME

    def _set_failure(self, message: dict, assessment: dict, reason: str) -> None:
        message["status"] = "failed"
        message["final_validation"] = assessment
        message["failure"] = {
            "stage": self.name,
            "exception_class": assessment.get(
                "exception_class", "ExecutionDrivenRefinementFailed"
            ),
            "message": reason,
        }
        message["send_to"] = SYSTEM_NAME

    def _repair_available(self, message: dict) -> bool:
        return message.get("try_times", 0) < self.refiner_max_attempts

    def _queue_repair(
        self,
        message: dict,
        sql: str,
        trigger: str,
        error_info: dict,
    ) -> None:
        candidate = self._refine(
            message.get("query", ""),
            message.get("evidence", "") or "",
            message.get("desc_str") or "",
            message.get("complete_desc_str") or message.get("desc_str") or "",
            message.get("pk_str") or "",
            message.get("columns_details_str") or "",
            message.get("fk_str") or "",
            error_info,
            self._matched_content(message),
        )
        message["try_times"] = message.get("try_times", 0) + 1
        message["pred"] = candidate
        message["fixed"] = True
        message["refiner_fixed"] = (
            candidate.strip() != (message.get("refiner_input_sql") or "").strip()
        )
        message.setdefault("refinement_history", []).append(
            {
                "trigger": trigger,
                "mode": "execution_repair",
                "attempt": message["try_times"],
                "input_sql": sql,
                "candidate_sql": candidate,
                "decision": "generated",
            }
        )
        message["send_to"] = JOIN_PATH_GUARD_NAME if self.enable_guard else SAGE_REFINER_NAME

    def _finish_executable(
        self,
        message: dict,
        sql: str,
        assessment: dict,
    ) -> None:
        normalized = sql
        if " || ' ' || " in normalized:
            normalized = normalized.replace(" || ' ' || ", ", ")
        normalized = normalized.replace("ASC LIMIT", "ASC NULLS LAST LIMIT")
        if normalized != sql:
            assessment = self._assessment(
                self._execute_sql(normalized, message["db_id"])
            )
            message.setdefault("execution_history", []).append(assessment)
        if assessment.get("executable"):
            self._set_success(message, normalized, assessment)
        else:
            self._set_failure(
                message,
                assessment,
                assessment.get("sqlite_error", "final SQL is not executable"),
            )

    def recover_terminal(self, message: dict) -> None:
        from core.aggregate_probe import needs_aggregate_probe
        from core.progressive_repair import progressive_repair, terminal_error
        from core.sql_join_guard import SQLJoinValidator

        if "progressive_repair_result" in message:
            return
        error = terminal_error(message, self.refiner_max_attempts)
        aggregate_probe = error is None and self.aggregate_probe and needs_aggregate_probe(message)
        if aggregate_probe:
            value = message["final_validation"]["data"][0][0]
            error = (
                f"The aggregate returned {value if value is not None else 'SQL NULL'}. "
                "This can be a legitimate answer. Check whether the filtered population is present "
                "and its values use the expected encoding. Test a specific assumption with one probe."
            )
        if error is None:
            return
        validate = None
        if self.enable_guard:
            validate = SQLJoinValidator(self.schema_registry.get(message["db_id"])).validate
        result = progressive_repair(message, error, LLM_API_FUC, self._execute_sql, validate,
                                    aggregate_probe=aggregate_probe)
        message["progressive_repair_result"] = result
        if result["decision"] == "accepted":
            if result["candidate_guard"] is not None:
                message.setdefault("join_validation_history", []).append(result["candidate_guard"])
            assessment = self._assessment(result["candidate_execution"])
            message.setdefault("execution_history", []).append(assessment)
            message["execution_trace"] = assessment
            self._set_success(message, result["candidate_sql"], assessment)

    def talk(self, message: dict):
        if message.get("send_to") != self.name:
            return
        self._message = message
        message["refiner_variant"] = "preserve_mixed_nulls" if self.preserve_mixed_nulls else "rewrite_mixed_nulls"
        sql = message.get("pred", message.get("final_sql"))
        if not isinstance(sql, str):
            sql = ""
        message.setdefault("refiner_input_sql", sql)

        static_error = message.pop("static_validation_error", None)
        if static_error is not None:
            if not self._repair_available(message):
                assessment = self._assessment(static_error)
                self._set_failure(
                    message,
                    assessment,
                    static_error.get("sqlite_error", "static validation failed"),
                )
                return
            self._queue_repair(
                message, sql, "static_validation_error", static_error
            )
            return

        if "error" in sql.casefold():
            message["try_times"] = 0
            message["send_to"] = SAGE_DRIVEN_DECOMPOSER_NAME
            message["pred"] = sql
            return

        assessment = self._assessment(self._execute_sql(sql, message["db_id"]))
        message["execution_trace"] = assessment
        message.setdefault("execution_history", []).append(assessment)

        try_times = message.get("try_times", 0)
        codes = set(assessment.get("anomaly_codes") or [])
        if not assessment.get("executable"):
            if not self._repair_available(message):
                self._set_failure(
                    message,
                    assessment,
                    assessment.get("sqlite_error", "repair budget exhausted"),
                )
                return
            self._queue_repair(
                message, sql, next(iter(codes), "execution_error"), assessment
            )
            return

        if "empty_result" in codes and self._repair_available(message):
            error_info = {**assessment, "sqlite_error": "no data selected"}
            self._queue_repair(
                message, sql, "empty_result", error_info
            )
            return

        if "partial_null" in codes and not self.preserve_mixed_nulls and self._repair_available(message):
            error_info = {**assessment, "sqlite_error": "None value existed"}
            self._queue_repair(message, sql, "partial_null", error_info)
            return

        message["try_times"] = try_times + 1
        self._finish_executable(message, sql, assessment)
