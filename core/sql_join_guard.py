"""SQLGlot-based static validation and targeted join repair for PCSL."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Mapping

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.optimizer.scope import Scope, traverse_scope

from core.const import (
    DEFAULT_REFINER_MAX_ATTEMPTS,
    SAGE_REFINER_NAME,
    JOIN_PATH_GUARD_NAME,
    PCSL_MAX_JOIN_REPAIRS,
    SYSTEM_NAME,
    join_path_refiner_template,
)
from core.schema_graph import DatabaseSchemaGraph, SchemaRegistry
from core.utils import parse_sql_from_string
from core.utils_difficult import extract_world_info


LLM_API_FUC = None
try:
    from core import api

    LLM_API_FUC = api.safe_call_llm
except Exception:
    from core import llm

    LLM_API_FUC = llm.safe_call_llm


TARGETABLE_JOIN_CODES = {
    "closure_shortcut",
    "missing_bridge",
    "wrong_join_columns",
}


@dataclass(frozen=True, order=True)
class ColumnOrigin:
    table: str
    column: str


@dataclass
class ValidationIssue:
    severity: str
    code: str
    message: str
    scope: str = ""
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
            "scope": self.scope,
            "details": self.details,
        }


@dataclass
class ValidationResult:
    sql: str
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def fatal_issues(self) -> list[ValidationIssue]:
        return [issue for issue in self.issues if issue.severity == "fatal"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [issue for issue in self.issues if issue.severity == "warning"]

    @property
    def valid(self) -> bool:
        return not self.fatal_issues

    @property
    def has_targetable_join_error(self) -> bool:
        return any(issue.code in TARGETABLE_JOIN_CODES for issue in self.fatal_issues)

    def to_dict(self) -> dict:
        return {
            "sql": self.sql,
            "valid": self.valid,
            "fatal_issues": [issue.to_dict() for issue in self.fatal_issues],
            "warnings": [issue.to_dict() for issue in self.warnings],
        }


@dataclass
class _SourceBinding:
    physical_table: str | None = None
    derived_scope: "_ScopeInfo | None" = None


@dataclass
class _ScopeInfo:
    scope: Scope
    label: str
    bindings: dict[str, _SourceBinding] = field(default_factory=dict)
    output_cache: dict[str, set[ColumnOrigin]] | None = None
    outputs_in_progress: bool = False


class SQLJoinValidator:
    """Validate one read-only SQLite query without executing it."""

    def __init__(self, graph: DatabaseSchemaGraph) -> None:
        self.graph = graph
        self._issues: list[ValidationIssue] = []
        self._issue_keys: set[tuple] = set()
        self._infos: dict[int, _ScopeInfo] = {}

    def _issue(
        self,
        severity: str,
        code: str,
        message: str,
        scope: str = "",
        **details,
    ) -> None:
        key = (severity, code, message, scope)
        if key in self._issue_keys:
            return
        self._issue_keys.add(key)
        self._issues.append(ValidationIssue(severity, code, message, scope, details))

    @staticmethod
    def _identifier_key(value: str) -> str:
        return str(value).strip().strip("`").casefold()

    @staticmethod
    def _belongs_to_scope(node: exp.Expression, expression: exp.Expression) -> bool:
        current: exp.Expression | None = node
        while current is not None:
            if isinstance(current, exp.Query):
                return current is expression
            current = current.parent
        return False

    def _binding_column(
        self, binding: _SourceBinding, column_name: str
    ) -> tuple[bool, set[ColumnOrigin]]:
        if binding.physical_table is not None:
            column = self.graph.canonical_column(binding.physical_table, column_name)
            if column is None:
                return False, set()
            return True, {ColumnOrigin(binding.physical_table, column)}
        if binding.derived_scope is not None:
            outputs = self._scope_outputs(binding.derived_scope)
            key = self._identifier_key(column_name)
            if key not in outputs:
                return False, set()
            return True, set(outputs[key])
        return False, set()

    def _find_binding(self, info: _ScopeInfo, qualifier: str) -> _SourceBinding | None:
        key = self._identifier_key(qualifier)
        current: Scope | None = info.scope
        while current is not None:
            current_info = self._infos.get(id(current))
            if current_info is not None and key in current_info.bindings:
                return current_info.bindings[key]
            current = current.parent
        return None

    def _resolve_column(
        self, info: _ScopeInfo, column: exp.Column
    ) -> tuple[str, set[ColumnOrigin]]:
        """Return ``known|unknown|ambiguous`` and physical lineage."""

        name = column.name
        qualifier = column.table
        if qualifier:
            binding = self._find_binding(info, qualifier)
            if binding is None:
                return "unknown_qualifier", set()
            known, origins = self._binding_column(binding, name)
            return ("known", origins) if known else ("unknown", set())

        # Output aliases are legal in ORDER BY/GROUP BY and have no new catalog
        # column to validate.
        select_aliases = {
            self._identifier_key(item.alias)
            for item in getattr(info.scope.expression, "selects", [])
            if item.alias
        }
        if self._identifier_key(name) in select_aliases:
            return "known", set()

        matches: list[set[ColumnOrigin]] = []
        current: Scope | None = info.scope
        while current is not None and not matches:
            current_info = self._infos.get(id(current))
            if current_info is not None:
                for binding in current_info.bindings.values():
                    known, origins = self._binding_column(binding, name)
                    if known:
                        matches.append(origins)
            current = current.parent
        if not matches:
            return "unknown", set()
        origins = set().union(*matches)
        if len(matches) > 1:
            return "ambiguous", origins
        return "known", origins

    def _scope_outputs(self, info: _ScopeInfo) -> dict[str, set[ColumnOrigin]]:
        if info.output_cache is not None:
            return info.output_cache
        if info.outputs_in_progress:
            return {}
        info.outputs_in_progress = True
        outputs: dict[str, set[ColumnOrigin]] = {}
        expression = info.scope.expression
        projections = list(getattr(expression, "selects", []))
        outer_columns = list(info.scope.outer_columns or [])
        for projection_index, projection in enumerate(projections):
            if isinstance(projection, exp.Star) or (
                isinstance(projection, exp.Column) and projection.is_star
            ):
                if isinstance(projection, exp.Column) and projection.table:
                    binding = self._find_binding(info, projection.table)
                    bindings = [binding] if binding is not None else []
                else:
                    bindings = list(info.bindings.values())
                for binding in bindings:
                    if binding.physical_table is not None:
                        for column in self.graph.columns[binding.physical_table]:
                            outputs[self._identifier_key(column)] = {
                                ColumnOrigin(binding.physical_table, column)
                            }
                    elif binding.derived_scope is not None:
                        outputs.update(self._scope_outputs(binding.derived_scope))
                continue
            name = (
                outer_columns[projection_index]
                if projection_index < len(outer_columns)
                else projection.alias_or_name
            )
            if not name:
                continue
            origins: set[ColumnOrigin] = set()
            for column in projection.find_all(exp.Column):
                if not self._belongs_to_scope(column, expression):
                    continue
                status, resolved = self._resolve_column(info, column)
                if status in {"known", "ambiguous"}:
                    origins.update(resolved)
            outputs[self._identifier_key(name)] = origins
        info.output_cache = outputs
        info.outputs_in_progress = False
        return outputs

    def _binding_tables(self, binding: _SourceBinding) -> set[str]:
        if binding.physical_table is not None:
            return {binding.physical_table}
        if binding.derived_scope is None:
            return set()
        origins = (
            set().union(*self._scope_outputs(binding.derived_scope).values())
            if self._scope_outputs(binding.derived_scope)
            else set()
        )
        if origins:
            return {origin.table for origin in origins}
        tables: set[str] = set()
        for child_binding in binding.derived_scope.bindings.values():
            tables.update(self._binding_tables(child_binding))
        return tables

    def _local_tables(self, info: _ScopeInfo) -> set[str]:
        tables: set[str] = set()
        for binding in info.bindings.values():
            tables.update(self._binding_tables(binding))
        return tables

    def _prepare_scopes(self, tree: exp.Expression) -> list[_ScopeInfo]:
        scopes = list(traverse_scope(tree))
        infos: list[_ScopeInfo] = []
        for index, scope in enumerate(scopes):
            info = _ScopeInfo(scope, f"scope_{index}:{type(scope.expression).__name__}")
            self._infos[id(scope)] = info
            infos.append(info)
        for info in infos:
            for alias, source in info.scope.sources.items():
                alias_key = self._identifier_key(alias)
                if isinstance(source, exp.Table):
                    table = self.graph.canonical_table(source.name)
                    if table is None:
                        self._issue(
                            "fatal",
                            "unknown_table",
                            f"Unknown physical table: {source.name}",
                            info.label,
                            table=source.name,
                        )
                    info.bindings[alias_key] = _SourceBinding(physical_table=table)
                elif isinstance(source, Scope):
                    info.bindings[alias_key] = _SourceBinding(
                        derived_scope=self._infos.get(id(source))
                    )
        return infos

    def _validate_columns(self, info: _ScopeInfo) -> None:
        for column in info.scope.columns:
            if column.is_star:
                continue
            status, origins = self._resolve_column(info, column)
            if status == "known":
                continue
            if status == "ambiguous":
                self._issue(
                    "warning",
                    "unresolved_unqualified_column",
                    f"Unqualified column is ambiguous: {column.sql()}",
                    info.label,
                    candidates=[
                        f"{origin.table}.{origin.column}" for origin in sorted(origins)
                    ],
                )
                continue
            if status == "unknown_qualifier":
                self._issue(
                    "fatal",
                    "unknown_table_alias",
                    f"Unknown table or alias in column: {column.sql()}",
                    info.label,
                    column=column.sql(),
                )
                continue
            if column.table:
                self._issue(
                    "fatal",
                    "unknown_column",
                    f"Unknown column: {column.sql()}",
                    info.label,
                    column=column.sql(),
                )
            elif not self.graph.columns_named(column.name):
                self._issue(
                    "fatal",
                    "unknown_column",
                    f"Unknown column: {column.sql()}",
                    info.label,
                    column=column.sql(),
                )
            else:
                self._issue(
                    "warning",
                    "unresolved_unqualified_column",
                    f"Could not resolve unqualified column in this scope: {column.sql()}",
                    info.label,
                    column=column.sql(),
                )

    @staticmethod
    def _closure_paths(closure: Mapping[str, object] | None) -> list[Mapping]:
        if not isinstance(closure, Mapping):
            return []
        paths = closure.get("paths", [])
        return (
            [path for path in paths if isinstance(path, Mapping)]
            if isinstance(paths, list)
            else []
        )

    def _path_relation(
        self,
        left: ColumnOrigin,
        right: ColumnOrigin,
        closure: Mapping[str, object] | None,
    ) -> str | None:
        for path in self._closure_paths(closure):
            tables = path.get("tables", [])
            if not isinstance(tables, list):
                continue
            if left.table not in tables or right.table not in tables:
                continue
            distance = abs(tables.index(left.table) - tables.index(right.table))
            if distance > 1:
                return "closure_shortcut"
            if distance == 1:
                return "wrong_join_columns"
        return None

    def _validate_equalities(
        self, info: _ScopeInfo, closure: Mapping[str, object] | None
    ) -> None:
        expression = info.scope.expression
        for equality in expression.find_all(exp.EQ):
            if not self._belongs_to_scope(equality, expression):
                continue
            left_expression, right_expression = equality.left, equality.right
            if not (
                isinstance(left_expression, exp.Column)
                and isinstance(right_expression, exp.Column)
            ):
                continue
            left_status, left_origins = self._resolve_column(info, left_expression)
            right_status, right_origins = self._resolve_column(info, right_expression)
            if left_status not in {"known", "ambiguous"} or right_status not in {
                "known",
                "ambiguous",
            }:
                continue
            if len(left_origins) != 1 or len(right_origins) != 1:
                continue
            left = next(iter(left_origins))
            right = next(iter(right_origins))
            if left.table == right.table:
                continue
            if self.graph.is_declared_join(
                left.table, left.column, right.table, right.column
            ):
                continue
            path_relation = self._path_relation(left, right, closure)
            if path_relation == "closure_shortcut":
                self._issue(
                    "fatal",
                    path_relation,
                    "Join bypasses a bridge table on the verified path: "
                    f"{left.table}.{left.column} = {right.table}.{right.column}",
                    info.label,
                    left=f"{left.table}.{left.column}",
                    right=f"{right.table}.{right.column}",
                )
            elif path_relation == "wrong_join_columns":
                self._issue(
                    "fatal",
                    path_relation,
                    "Join uses columns that are not a declared FK on the verified path: "
                    f"{left.table}.{left.column} = {right.table}.{right.column}",
                    info.label,
                    left=f"{left.table}.{left.column}",
                    right=f"{right.table}.{right.column}",
                )
            else:
                self._issue(
                    "warning",
                    "undeclared_join",
                    "Equality join is absent from declared FK metadata: "
                    f"{left.table}.{left.column} = {right.table}.{right.column}",
                    info.label,
                    left=f"{left.table}.{left.column}",
                    right=f"{right.table}.{right.column}",
                )

        for join in expression.args.get("joins") or []:
            condition = join.args.get("on")
            if condition is None:
                continue
            scoped_equalities = [
                equality
                for equality in condition.find_all(exp.EQ)
                if self._belongs_to_scope(equality, expression)
            ]
            if not scoped_equalities:
                self._issue(
                    "warning",
                    "non_equi_join",
                    f"JOIN has no column equality: {join.sql()}",
                    info.label,
                )

    def _validate_bridges(
        self, info: _ScopeInfo, closure: Mapping[str, object] | None
    ) -> None:
        local_tables = self._local_tables(info)
        for path in self._closure_paths(closure):
            tables = path.get("tables", [])
            terminals = path.get("terminals", [])
            if not (
                isinstance(tables, list)
                and isinstance(terminals, list)
                and len(terminals) == 2
            ):
                continue
            if not set(terminals).issubset(local_tables):
                continue
            missing = [table for table in tables if table not in local_tables]
            if missing:
                self._issue(
                    "fatal",
                    "missing_bridge",
                    "Verified endpoints occur in one query block without bridge "
                    f"table(s): {', '.join(missing)}",
                    info.label,
                    terminals=terminals,
                    path=tables,
                    missing=missing,
                )

    def validate(
        self, sql: str, closure: Mapping[str, object] | None = None
    ) -> ValidationResult:
        self._issues = []
        self._issue_keys = set()
        self._infos = {}
        try:
            statements = sqlglot.parse(sql, read="sqlite")
        except (ParseError, TokenError, ValueError) as exc:
            self._issue("fatal", "parse_error", f"SQL parse error: {exc}")
            return ValidationResult(sql, self._issues)
        statements = [statement for statement in statements if statement is not None]
        if len(statements) != 1:
            self._issue(
                "fatal",
                "multiple_statements",
                f"Expected one SQL statement, found {len(statements)}",
            )
            return ValidationResult(sql, self._issues)
        tree = statements[0]
        if not isinstance(tree, exp.Query):
            self._issue(
                "fatal",
                "non_readonly_statement",
                f"Only read-only SELECT queries are allowed, got {type(tree).__name__}",
            )
            return ValidationResult(sql, self._issues)
        forbidden = (
            exp.Insert,
            exp.Update,
            exp.Delete,
            exp.Create,
            exp.Drop,
            exp.Alter,
        )
        if any(tree.find(node_type) is not None for node_type in forbidden):
            self._issue(
                "fatal",
                "non_readonly_statement",
                "Query contains a data-changing statement",
            )
            return ValidationResult(sql, self._issues)

        infos = self._prepare_scopes(tree)
        for info in infos:
            self._validate_columns(info)
            self._validate_equalities(info, closure)
            self._validate_bridges(info, closure)
        return ValidationResult(sql, self._issues)


def non_join_fingerprint(sql: str) -> str:
    """Canonical AST fingerprint with FROM/JOIN/ON content removed."""

    statements = [
        statement
        for statement in sqlglot.parse(sql, read="sqlite")
        if statement is not None
    ]
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("fingerprint requires exactly one read-only query")
    original = statements[0]

    def stripped_sql(expression: exp.Expression) -> str:
        clone = expression.copy()
        selects = [clone] if isinstance(clone, exp.Select) else []
        selects.extend(clone.find_all(exp.Select))
        seen: set[int] = set()
        for select in selects:
            if id(select) in seen:
                continue
            seen.add(id(select))
            select.set("from_", None)
            select.set("joins", [])
        return clone.sql(dialect="sqlite", normalize=True, pretty=False)

    # The root skeleton preserves WITH/set-operation structure. Detached block
    # fingerprints additionally preserve SELECT/WHERE/etc. inside FROM subqueries,
    # which disappear from the root when its FROM clause is removed.
    query_blocks = [original] if isinstance(original, exp.Select) else []
    query_blocks.extend(original.find_all(exp.Select))
    fingerprints = {
        "root": stripped_sql(original),
        "query_blocks": [stripped_sql(block) for block in query_blocks],
    }
    return json.dumps(fingerprints, ensure_ascii=False, sort_keys=True)


class Join_Path_Guard:
    """Agent that gates execution and performs at most one targeted join repair."""

    name = JOIN_PATH_GUARD_NAME
    description = "Validate SQL structure against schema and verified FK paths"

    def __init__(self, schema_registry: SchemaRegistry, refiner_max_attempts: int = DEFAULT_REFINER_MAX_ATTEMPTS) -> None:
        self.schema_registry = schema_registry
        self.refiner_max_attempts = refiner_max_attempts
        self._message: dict = {}

    @staticmethod
    def _validation_error(result: ValidationResult) -> dict:
        messages = [issue.message for issue in result.fatal_issues]
        return {
            "sql": result.sql,
            "sqlite_error": "PCSL static validation: " + " | ".join(messages),
            "exception_class": "StaticSQLValidationError",
        }

    def _targeted_repair(
        self, message: dict, result: ValidationResult
    ) -> tuple[str | None, dict]:
        prompt = join_path_refiner_template.format(
            query=message.get("query", ""),
            evidence=message.get("evidence", "") or "",
            verified_paths=message.get("verified_join_path_str", ""),
            validation_errors="\n".join(
                f"- {issue.message}" for issue in result.fatal_issues
            ),
            sql=result.sql,
        )
        word_info = extract_world_info(message)
        reply = LLM_API_FUC(prompt, **word_info)
        candidate = parse_sql_from_string(reply)
        record = {
            "input_sql": result.sql,
            "candidate_sql": candidate,
            "accepted": False,
            "reason": "",
        }
        if candidate.startswith("error:"):
            record["reason"] = "no SQL block in path-refiner response"
            return None, record
        try:
            unchanged = non_join_fingerprint(result.sql) == non_join_fingerprint(
                candidate
            )
        except Exception as exc:
            record["reason"] = f"candidate fingerprint failed: {exc}"
            return None, record
        if not unchanged:
            record["reason"] = "path refiner changed a non-join clause"
            return None, record
        record["accepted"] = True
        record["reason"] = "non-join fingerprint preserved"
        return candidate, record

    def talk(self, message: dict) -> None:
        if message.get("send_to") != self.name:
            return
        self._message = message
        sql = message.get("pred", message.get("final_sql"))
        if not isinstance(sql, str):
            sql = ""
        graph = self.schema_registry.get(message["db_id"])
        result = SQLJoinValidator(graph).validate(sql, message.get("schema_linking"))
        message.setdefault("join_validation_history", []).append(result.to_dict())
        if result.valid:
            message.pop("static_validation_error", None)
            message["send_to"] = SAGE_REFINER_NAME
            return

        repair_history = message.setdefault("join_path_repair_history", [])
        if result.has_targetable_join_error and len(repair_history) < PCSL_MAX_JOIN_REPAIRS:
            try:
                candidate, repair_record = self._targeted_repair(message, result)
            except Exception as exc:
                from core.llm import EmptyLLMResponseError, LLMCallError
                if isinstance(exc, (LLMCallError, EmptyLLMResponseError)):
                    raise
                candidate = None
                repair_record = {
                    "input_sql": sql,
                    "candidate_sql": "",
                    "accepted": False,
                    "reason": f"path refiner failed: {exc}",
                }
            repair_history.append(repair_record)
            if candidate is not None:
                message["pred"] = candidate
                message["fixed"] = True
                message["send_to"] = JOIN_PATH_GUARD_NAME
                return

        # The existing error refiner gets a chance to repair non-targetable errors,
        # or a rejected/exhausted path repair, but it receives the static error and
        # must not execute the invalid SQL first.
        if message.get("try_times", 0) < self.refiner_max_attempts:
            message["static_validation_error"] = self._validation_error(result)
            message["send_to"] = SAGE_REFINER_NAME
            return

        message["failure"] = {
            "stage": JOIN_PATH_GUARD_NAME,
            "exception_class": "StaticSQLValidationError",
            "message": self._validation_error(result)["sqlite_error"],
        }
        message["status"] = "failed"
        message["send_to"] = SYSTEM_NAME
