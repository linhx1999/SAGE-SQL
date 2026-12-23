"""Schema registry and foreign-key path closure for PCSL.

The registry deliberately trusts only declared metadata: BIRD/Spider ``tables.json``
and SQLite PRAGMA records.  It never infers relationships from overlapping values.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations
import json
from pathlib import Path
import re
import sqlite3
from typing import Iterable, Mapping, Sequence


PCSL_TOP_K = 3


def _key(value: str) -> str:
    return str(value).strip().strip("`").casefold()


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


@dataclass(frozen=True)
class ForeignKeyEdge:
    """One directed, column-level foreign-key declaration."""

    from_table: str
    from_column: str
    to_table: str
    to_column: str
    sources: tuple[str, ...] = ()

    @property
    def edge_id(self) -> str:
        return f"{self.from_table}.{self.from_column}={self.to_table}.{self.to_column}"

    def to_dict(self) -> dict:
        return {
            "id": self.edge_id,
            "from_table": self.from_table,
            "from_column": self.from_column,
            "to_table": self.to_table,
            "to_column": self.to_column,
            "sources": list(self.sources),
        }


@dataclass(frozen=True)
class JoinHop:
    """The chosen column edge for one adjacent pair of tables."""

    left_table: str
    right_table: str
    edge: ForeignKeyEdge
    alternatives: tuple[ForeignKeyEdge, ...] = ()

    def to_dict(self) -> dict:
        return {
            "left_table": self.left_table,
            "right_table": self.right_table,
            "edge": self.edge.to_dict(),
            "alternatives": [edge.to_dict() for edge in self.alternatives],
        }


@dataclass(frozen=True)
class VerifiedJoinPath:
    """A selected shortest path connecting two terminal tables."""

    terminals: tuple[str, str]
    tables: tuple[str, ...]
    hops: tuple[JoinHop, ...]

    def to_dict(self) -> dict:
        return {
            "terminals": list(self.terminals),
            "tables": list(self.tables),
            "hops": [hop.to_dict() for hop in self.hops],
        }


@dataclass
class ClosureResult:
    """Serializable result of path-closing a selector schema."""

    status: str
    terminal_tables: list[str]
    path_closed_schema: dict[str, list[str]]
    paths: list[VerifiedJoinPath] = field(default_factory=list)
    bridge_tables: list[str] = field(default_factory=list)
    invalid_selector_columns: list[str] = field(default_factory=list)
    connected: bool = True
    ambiguous: bool = False
    candidate_paths: dict[str, list[list[str]]] = field(default_factory=dict)
    fallback_reason: str = ""

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "terminal_tables": self.terminal_tables,
            "path_closed_schema": self.path_closed_schema,
            "paths": [path.to_dict() for path in self.paths],
            "bridge_tables": self.bridge_tables,
            "invalid_selector_columns": self.invalid_selector_columns,
            "connected": self.connected,
            "ambiguous": self.ambiguous,
            "candidate_paths": self.candidate_paths,
            "fallback_reason": self.fallback_reason,
        }


class DatabaseSchemaGraph:
    """Canonical schema catalog plus an undirected table-level FK graph."""

    def __init__(
        self,
        db_id: str,
        tables: Sequence[str],
        columns: Mapping[str, Sequence[str]],
        primary_keys: Mapping[str, Sequence[str]],
        foreign_keys: Sequence[ForeignKeyEdge],
    ) -> None:
        self.db_id = db_id
        self.tables = tuple(tables)
        self.columns = {table: tuple(columns.get(table, ())) for table in self.tables}
        self.primary_keys = {
            table: tuple(primary_keys.get(table, ())) for table in self.tables
        }
        self.foreign_keys = tuple(
            sorted(foreign_keys, key=lambda edge: edge.edge_id.casefold())
        )
        self._table_names = {_key(table): table for table in self.tables}
        self._column_names = {
            table: {_key(column): column for column in self.columns[table]}
            for table in self.tables
        }
        self._groups: dict[tuple[str, str], tuple[ForeignKeyEdge, ...]] = {}
        grouped: dict[tuple[str, str], list[ForeignKeyEdge]] = {}
        for edge in self.foreign_keys:
            pair = self.table_pair(edge.from_table, edge.to_table)
            grouped.setdefault(pair, []).append(edge)
        for pair, edges in grouped.items():
            self._groups[pair] = tuple(
                sorted(edges, key=lambda edge: edge.edge_id.casefold())
            )
        self._neighbors: dict[str, set[str]] = {table: set() for table in self.tables}
        for left, right in self._groups:
            self._neighbors[left].add(right)
            self._neighbors[right].add(left)

    @staticmethod
    def table_pair(left: str, right: str) -> tuple[str, str]:
        return tuple(sorted((left, right), key=str.casefold))  # type: ignore[return-value]

    @staticmethod
    def pair_key(left: str, right: str) -> str:
        return "|".join(DatabaseSchemaGraph.table_pair(left, right))

    def canonical_table(self, table: str | None) -> str | None:
        if table is None:
            return None
        return self._table_names.get(_key(table))

    def canonical_column(self, table: str, column: str | None) -> str | None:
        canonical_table = self.canonical_table(table)
        if canonical_table is None or column is None:
            return None
        return self._column_names[canonical_table].get(_key(column))

    def has_column(self, table: str, column: str) -> bool:
        return self.canonical_column(table, column) is not None

    def columns_named(self, column: str) -> list[tuple[str, str]]:
        matches = []
        for table in self.tables:
            canonical = self.canonical_column(table, column)
            if canonical is not None:
                matches.append((table, canonical))
        return matches

    def edges_between(self, left: str, right: str) -> tuple[ForeignKeyEdge, ...]:
        canonical_left = self.canonical_table(left)
        canonical_right = self.canonical_table(right)
        if canonical_left is None or canonical_right is None:
            return ()
        return self._groups.get(self.table_pair(canonical_left, canonical_right), ())

    def is_declared_join(
        self,
        left_table: str,
        left_column: str,
        right_table: str,
        right_column: str,
    ) -> bool:
        left_table = self.canonical_table(left_table) or left_table
        right_table = self.canonical_table(right_table) or right_table
        left_column = self.canonical_column(left_table, left_column) or left_column
        right_column = self.canonical_column(right_table, right_column) or right_column
        wanted = {
            (
                _key(left_table),
                _key(left_column),
                _key(right_table),
                _key(right_column),
            ),
            (
                _key(right_table),
                _key(right_column),
                _key(left_table),
                _key(left_column),
            ),
        }
        return any(
            (
                _key(edge.from_table),
                _key(edge.from_column),
                _key(edge.to_table),
                _key(edge.to_column),
            )
            in wanted
            for edge in self.edges_between(left_table, right_table)
        )

    def normalize_schema(
        self, selected_schema: Mapping[str, object] | None
    ) -> tuple[dict[str, list[str]], list[str]]:
        normalized: dict[str, list[str]] = {}
        invalid: list[str] = []
        for raw_table, raw_columns in (selected_schema or {}).items():
            table = self.canonical_table(str(raw_table))
            if table is None:
                invalid.append(str(raw_table))
                continue
            if raw_columns == "keep_all":
                normalized[table] = list(self.columns[table])
                continue
            if raw_columns == "drop_all":
                normalized.setdefault(table, [])
                continue
            if not isinstance(raw_columns, (list, tuple, set)):
                invalid.append(str(raw_table))
                continue
            for raw_column in raw_columns:
                column = self.canonical_column(table, str(raw_column))
                if column is None:
                    invalid.append(f"{raw_table}.{raw_column}")
                    continue
                normalized.setdefault(table, [])
                if column not in normalized[table]:
                    normalized[table].append(column)
        return normalized, sorted(set(invalid), key=str.casefold)

    def normalize_entity_schema(
        self, entity_schema: Mapping[str, object] | None
    ) -> tuple[dict[str, list[str]], dict[str, list[str]], list[str]]:
        """Validate ``entity -> [table.column]`` while retaining entity keys."""

        entities: dict[str, list[str]] = {}
        grouped: dict[str, list[str]] = {}
        invalid: list[str] = []
        for entity, values in (entity_schema or {}).items():
            if not isinstance(values, (list, tuple)):
                invalid.append(str(entity))
                entities[str(entity)] = []
                continue
            valid_refs: list[str] = []
            for value in values:
                reference = str(value).strip()
                if "." not in reference:
                    invalid.append(reference)
                    continue
                raw_table, raw_column = reference.split(".", 1)
                table = self.canonical_table(raw_table)
                column = (
                    self.canonical_column(table, raw_column)
                    if table is not None
                    else None
                )
                if table is None or column is None:
                    invalid.append(reference)
                    continue
                canonical_ref = f"{table}.{column}"
                valid_refs.append(canonical_ref)
                grouped.setdefault(table, [])
                if column not in grouped[table]:
                    grouped[table].append(column)
            entities[str(entity)] = valid_refs
        return entities, grouped, sorted(set(invalid), key=str.casefold)

    def matched_value_schema(
        self, matched_values: Iterable[str]
    ) -> dict[str, list[str]]:
        selected: dict[str, list[str]] = {}
        pattern = re.compile(r"^\s*`?([^.`]+?)`?\.\s*`?([^`=]+?)`?\s*=")
        for value in matched_values:
            match = pattern.search(str(value))
            if match is None:
                continue
            table = self.canonical_table(match.group(1))
            column = (
                self.canonical_column(table, match.group(2))
                if table is not None
                else None
            )
            if table is not None and column is not None:
                selected.setdefault(table, [])
                if column not in selected[table]:
                    selected[table].append(column)
        return selected

    def unique_evidence_columns(self, evidence: str | None) -> list[str]:
        """Return explicitly named columns that resolve to exactly one table."""

        if not evidence:
            return []
        result: set[str] = set()
        dotted = re.compile(
            r"(?:`([^`]+)`|([A-Za-z_][A-Za-z0-9_]*))\."
            r"(?:`([^`]+)`|([A-Za-z_][A-Za-z0-9_]*))"
        )
        for quoted_table, table_name, quoted_column, column_name in dotted.findall(
            evidence
        ):
            raw_table = quoted_table or table_name
            raw_column = quoted_column or column_name
            table = self.canonical_table(raw_table)
            column = (
                self.canonical_column(table, raw_column) if table is not None else None
            )
            if table is not None and column is not None:
                result.add(f"{table}.{column}")

        tokens = set(re.findall(r"`([^`]+)`", evidence))
        tokens.update(
            token
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", evidence)
            if "_" in token or any(character.isdigit() for character in token)
        )
        for token in tokens:
            matches = self.columns_named(token)
            if len(matches) == 1:
                result.add(f"{matches[0][0]}.{matches[0][1]}")
        return sorted(result, key=str.casefold)

    def shortest_paths(
        self, start: str, end: str, top_k: int = PCSL_TOP_K
    ) -> list[tuple[str, ...]]:
        start = self.canonical_table(start) or start
        end = self.canonical_table(end) or end
        if start not in self._neighbors or end not in self._neighbors:
            return []
        if start == end:
            return [(start,)]
        queue: list[tuple[str, ...]] = [(start,)]
        shortest_length: int | None = None
        results: list[tuple[str, ...]] = []
        cursor = 0
        while cursor < len(queue):
            path = queue[cursor]
            cursor += 1
            if shortest_length is not None and len(path) > shortest_length:
                break
            tail = path[-1]
            for neighbor in sorted(self._neighbors[tail], key=str.casefold):
                if neighbor in path:
                    continue
                candidate = path + (neighbor,)
                if shortest_length is not None and len(candidate) > shortest_length:
                    continue
                if neighbor == end:
                    shortest_length = len(candidate)
                    results.append(candidate)
                elif shortest_length is None:
                    queue.append(candidate)
            if len(results) >= top_k and shortest_length is not None:
                # Continue only through paths that can still produce another equal shortest
                # result; slicing below remains a hard bound.
                queue = [path for path in queue[cursor:] if len(path) < shortest_length]
                cursor = 0
        return results[:top_k]

    def _path_soft_score(
        self, path: Sequence[str], soft_schema: Mapping[str, Sequence[str]]
    ) -> int:
        covered_tables = {table for table in path if table in soft_schema}
        covered_columns: set[tuple[str, str]] = set()
        for left, right in zip(path, path[1:]):
            for edge in self.edges_between(left, right):
                if edge.from_column in soft_schema.get(edge.from_table, ()):
                    covered_columns.add((edge.from_table, edge.from_column))
                if edge.to_column in soft_schema.get(edge.to_table, ()):
                    covered_columns.add((edge.to_table, edge.to_column))
        return len(covered_tables) + len(covered_columns)

    def _rank_paths(
        self,
        paths: Sequence[tuple[str, ...]],
        soft_schema: Mapping[str, Sequence[str]],
    ) -> list[tuple[str, ...]]:
        return sorted(
            paths,
            key=lambda path: (
                -self._path_soft_score(path, soft_schema),
                tuple(table.casefold() for table in path),
            ),
        )

    def _choose_edge(
        self,
        left: str,
        right: str,
        soft_schema: Mapping[str, Sequence[str]],
        requested_index: int | None,
    ) -> tuple[ForeignKeyEdge, tuple[ForeignKeyEdge, ...]]:
        edges = list(self.edges_between(left, right))
        edges.sort(
            key=lambda edge: (
                -int(edge.from_column in soft_schema.get(edge.from_table, ()))
                - int(edge.to_column in soft_schema.get(edge.to_table, ())),
                edge.edge_id.casefold(),
            )
        )
        index = requested_index if isinstance(requested_index, int) else 0
        if index < 0 or index >= len(edges):
            index = 0
        chosen = edges[index]
        return chosen, tuple(edge for edge in edges if edge != chosen)

    def close_schema(
        self,
        selected_schema: Mapping[str, object] | None,
        terminal_tables: Sequence[str],
        *,
        soft_schema: Mapping[str, Sequence[str]] | None = None,
        invalid_selector_columns: Sequence[str] = (),
        path_choices: Mapping[str, int] | None = None,
        edge_choices: Mapping[str, int] | None = None,
        top_k: int = PCSL_TOP_K,
    ) -> ClosureResult:
        """Connect terminals with a deterministic metric-closure MST."""

        selected, newly_invalid = self.normalize_schema(selected_schema)
        soft, _ = self.normalize_schema(soft_schema)
        invalid = sorted(
            set(invalid_selector_columns) | set(newly_invalid), key=str.casefold
        )
        terminals: list[str] = []
        for raw_table in terminal_tables:
            table = self.canonical_table(raw_table)
            if table is not None and table not in terminals:
                terminals.append(table)
        terminals.sort(key=str.casefold)
        if len(terminals) < 2:
            return ClosureResult(
                status="single_terminal" if terminals else "no_terminal",
                terminal_tables=terminals,
                path_closed_schema=selected,
                invalid_selector_columns=invalid,
            )

        # Build the complete terminal graph using shortest-path distance.
        metric_edges: list[tuple[int, str, str, list[tuple[str, ...]]]] = []
        candidate_paths: dict[str, list[list[str]]] = {}
        disconnected_pairs: list[str] = []
        for index, left in enumerate(terminals):
            for right in terminals[index + 1 :]:
                paths = self.shortest_paths(left, right, top_k=top_k)
                pair_key = self.pair_key(left, right)
                if not paths:
                    disconnected_pairs.append(pair_key)
                    continue
                ranked = self._rank_paths(paths, soft)
                candidate_paths[pair_key] = [list(path) for path in ranked]
                metric_edges.append((len(ranked[0]) - 1, left, right, ranked))

        # Kruskal over the metric closure.  A disconnected terminal graph triggers
        # the explicit full-schema fallback rather than an invented relationship.
        parent = {table: table for table in terminals}

        def find(table: str) -> str:
            while parent[table] != table:
                parent[table] = parent[parent[table]]
                table = parent[table]
            return table

        selected_metric_edges: list[tuple[str, str, list[tuple[str, ...]]]] = []
        for _, left, right, paths in sorted(
            metric_edges,
            key=lambda item: (item[0], item[1].casefold(), item[2].casefold()),
        ):
            left_root, right_root = find(left), find(right)
            if left_root == right_root:
                continue
            parent[left_root] = right_root
            selected_metric_edges.append((left, right, paths))
            if len(selected_metric_edges) == len(terminals) - 1:
                break

        if len(selected_metric_edges) != len(terminals) - 1:
            full_schema = {table: list(self.columns[table]) for table in self.tables}
            reason = "disconnected terminal tables"
            if disconnected_pairs:
                reason += ": " + ", ".join(disconnected_pairs)
            return ClosureResult(
                status="disconnected_fallback",
                terminal_tables=terminals,
                path_closed_schema=full_schema,
                invalid_selector_columns=invalid,
                connected=False,
                candidate_paths=candidate_paths,
                fallback_reason=reason,
            )

        closed = {table: list(columns) for table, columns in selected.items()}
        verified_paths: list[VerifiedJoinPath] = []
        bridge_tables: set[str] = set()
        ambiguous = False
        path_choices = path_choices or {}
        edge_choices = edge_choices or {}
        for left, right, paths in selected_metric_edges:
            pair_key = self.pair_key(left, right)
            requested_path = path_choices.get(pair_key, 0)
            if not isinstance(requested_path, int) or not 0 <= requested_path < len(
                paths
            ):
                requested_path = 0
            path = paths[requested_path]
            ambiguous = ambiguous or len(paths) > 1
            hops: list[JoinHop] = []
            for hop_left, hop_right in zip(path, path[1:]):
                hop_key = self.pair_key(hop_left, hop_right)
                edge, alternatives = self._choose_edge(
                    hop_left,
                    hop_right,
                    soft,
                    edge_choices.get(hop_key),
                )
                ambiguous = ambiguous or bool(alternatives)
                hops.append(JoinHop(hop_left, hop_right, edge, alternatives))
                for table, column in (
                    (edge.from_table, edge.from_column),
                    (edge.to_table, edge.to_column),
                ):
                    closed.setdefault(table, [])
                    if column not in closed[table]:
                        closed[table].append(column)
            for table in path:
                closed.setdefault(table, [])
                if table not in terminals:
                    bridge_tables.add(table)
            verified_paths.append(
                VerifiedJoinPath((left, right), tuple(path), tuple(hops))
            )

        ordered_closed = {
            table: closed[table] for table in self.tables if table in closed
        }
        return ClosureResult(
            status="closed",
            terminal_tables=terminals,
            path_closed_schema=ordered_closed,
            paths=verified_paths,
            bridge_tables=sorted(bridge_tables, key=str.casefold),
            invalid_selector_columns=invalid,
            connected=True,
            ambiguous=ambiguous,
            candidate_paths=candidate_paths,
        )

    def format_verified_paths(self, closure: Mapping[str, object]) -> str:
        lines: list[str] = []
        for path in closure.get("paths", []) or []:
            if not isinstance(path, Mapping):
                continue
            tables = path.get("tables", [])
            if isinstance(tables, list):
                lines.append("Table path: " + " -> ".join(map(str, tables)))
            for hop in path.get("hops", []) or []:
                if not isinstance(hop, Mapping):
                    continue
                edge = hop.get("edge", {})
                if isinstance(edge, Mapping):
                    lines.append(
                        "  JOIN "
                        f"{edge.get('from_table')}.`{edge.get('from_column')}` = "
                        f"{edge.get('to_table')}.`{edge.get('to_column')}`"
                    )
                alternatives = hop.get("alternatives", [])
                if isinstance(alternatives, list) and alternatives:
                    alt_text = []
                    for alternative in alternatives:
                        if isinstance(alternative, Mapping):
                            alt_text.append(
                                f"{alternative.get('from_table')}.`{alternative.get('from_column')}` = "
                                f"{alternative.get('to_table')}.`{alternative.get('to_column')}`"
                            )
                    if alt_text:
                        lines.append(
                            "  Parallel FK alternatives: " + "; ".join(alt_text)
                        )
        bridges = closure.get("bridge_tables", [])
        if isinstance(bridges, list) and bridges:
            lines.append("Bridge tables: " + ", ".join(map(str, bridges)))
        return "\n".join(lines)

    def shared_parent_notes(
        self, closure: Mapping[str, object], entity_schema: Mapping[str, Sequence[str]],
    ) -> str:
        """Explain an alternative association supported by separate question phrases."""
        candidates = closure.get("candidate_paths")
        if not isinstance(candidates, Mapping) or not candidates or not entity_schema:
            return ""
        mentions: dict[str, set[str]] = defaultdict(set)
        for phrase, columns in entity_schema.items():
            if isinstance(columns, (list, tuple)):
                for column in columns:
                    if isinstance(column, str):
                        mentions[column.casefold()].add(phrase)
        children: dict[tuple[str, str], set[str]] = defaultdict(set)
        for path in closure.get("paths") or ():
            if not isinstance(path, Mapping):
                continue
            hops = path.get("hops")
            if not isinstance(hops, (list, tuple)) or len(hops) != 1 or not isinstance(hops[0], Mapping):
                continue
            edge = hops[0].get("edge")
            if not isinstance(edge, Mapping):
                continue
            source, parent, key = edge.get("from_table"), edge.get("to_table"), edge.get("to_column")
            if (source in self.columns and self.primary_keys.get(parent) == (key,)
                    and self.primary_keys[source] != (edge.get("from_column"),)):
                children[parent, key].add(source)

        lines = []
        for (parent, key), tables in sorted(children.items()):
            for left, right in combinations(sorted(tables, key=str.casefold), 2):
                # The spanning tree has already linked both entities to the parent.
                # Their own terminal pair can still have a declared association table.
                for path in candidates.get(self.pair_key(left, right)) or ():
                    if not isinstance(path, (list, tuple)) or len(path) != 3 or path[1] == parent:
                        continue
                    bridge = path[1]
                    edges = [
                        edge
                        for entity in (left, right)
                        for edge in self.edges_between(bridge, entity)
                        if edge.from_table == bridge
                        and edge.to_table == entity
                        and self.primary_keys[entity] == (edge.to_column,)
                    ]
                    if (len(edges) != 2 or {edge.to_table for edge in edges} != {left, right}
                            or edges[0].from_column == edges[1].from_column):
                        continue
                    # A single ambiguous phrase can nominate both keys. Require a
                    # separate Selector phrase for each side before suggesting a join.
                    left_mentions, right_mentions = (
                        mentions[f"{bridge}.{edge.from_column}".casefold()] for edge in edges
                    )
                    if left_mentions.issubset(right_mentions) or right_mentions.issubset(left_mentions):
                        continue
                    links = " and ".join(
                        f"{bridge}.`{edge.from_column}` = {edge.to_table}.`{edge.to_column}`"
                        for edge in edges
                    )
                    lines.append(
                        f"- Joining {left} and {right} through {parent}.`{key}` pairs rows "
                        f"that share a {parent} row. A {bridge} row records a specific pair "
                        f"through {links}."
                    )
        return "\n".join(lines)


class SchemaRegistry:
    """Lazily construct one :class:`DatabaseSchemaGraph` per database."""

    def __init__(self, tables_json_path: str, data_path: str) -> None:
        self.tables_json_path = str(tables_json_path)
        self.data_path = Path(data_path)
        with open(self.tables_json_path, encoding="utf-8") as file_obj:
            entries = json.load(file_obj)
        self._metadata = {str(entry["db_id"]): entry for entry in entries}
        self._graphs: dict[str, DatabaseSchemaGraph] = {}

    @property
    def db_ids(self) -> tuple[str, ...]:
        return tuple(self._metadata)

    def get(self, db_id: str) -> DatabaseSchemaGraph:
        if db_id not in self._graphs:
            if db_id not in self._metadata:
                raise KeyError(f"database {db_id!r} is absent from tables.json")
            self._graphs[db_id] = self._build_graph(db_id, self._metadata[db_id])
        return self._graphs[db_id]

    def _database_path(self, db_id: str) -> Path:
        candidates = (
            self.data_path / db_id / f"{db_id}.sqlite",
            self.data_path / f"{db_id}.sqlite",
        )
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return candidates[0]

    def _build_graph(
        self, db_id: str, metadata: Mapping[str, object]
    ) -> DatabaseSchemaGraph:
        table_names = list(
            metadata.get("table_names_original") or metadata.get("table_names") or []
        )
        columns: dict[str, list[str]] = {table: [] for table in table_names}
        indexed_columns: list[tuple[int, str]] = []
        for raw_table_index, raw_column in (
            metadata.get("column_names_original", []) or []
        ):
            table_index = int(raw_table_index)
            column = str(raw_column)
            indexed_columns.append((table_index, column))
            if table_index >= 0 and table_index < len(table_names):
                columns[table_names[table_index]].append(column)
        primary_keys: dict[str, list[str]] = {table: [] for table in table_names}

        def add_primary_key(column_index: int) -> None:
            if not 0 <= column_index < len(indexed_columns):
                return
            table_index, column = indexed_columns[column_index]
            if 0 <= table_index < len(table_names):
                table = table_names[table_index]
                if column not in primary_keys[table]:
                    primary_keys[table].append(column)

        for primary_key in metadata.get("primary_keys", []) or []:
            if isinstance(primary_key, list):
                for column_index in primary_key:
                    add_primary_key(int(column_index))
            else:
                add_primary_key(int(primary_key))

        edge_sources: dict[tuple[str, str, str, str], set[str]] = {}

        def add_edge(
            from_table: str,
            from_column: str,
            to_table: str,
            to_column: str,
            source: str,
        ) -> None:
            identity = frozenset(
                {
                    (_key(from_table), _key(from_column)),
                    (_key(to_table), _key(to_column)),
                }
            )
            existing = next(
                (
                    key
                    for key in edge_sources
                    if frozenset(
                        {
                            (_key(key[0]), _key(key[1])),
                            (_key(key[2]), _key(key[3])),
                        }
                    )
                    == identity
                ),
                None,
            )
            display_key = existing or (
                from_table,
                from_column,
                to_table,
                to_column,
            )
            edge_sources.setdefault(display_key, set()).add(source)

        for raw_from_index, raw_to_index in metadata.get("foreign_keys", []) or []:
            from_index, to_index = int(raw_from_index), int(raw_to_index)
            if not (
                0 <= from_index < len(indexed_columns)
                and 0 <= to_index < len(indexed_columns)
            ):
                continue
            from_table_index, from_column = indexed_columns[from_index]
            to_table_index, to_column = indexed_columns[to_index]
            if from_table_index < 0 or to_table_index < 0:
                continue
            add_edge(
                table_names[from_table_index],
                from_column,
                table_names[to_table_index],
                to_column,
                "tables_json",
            )

        database_path = self._database_path(db_id)
        if database_path.is_file():
            with sqlite3.connect(database_path) as connection:
                table_rows = connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                sqlite_tables = [str(row[0]) for row in table_rows]
                table_lookup = {_key(table): table for table in table_names}
                for sqlite_table in sqlite_tables:
                    if _key(sqlite_table) not in table_lookup:
                        table_names.append(sqlite_table)
                        table_lookup[_key(sqlite_table)] = sqlite_table
                        columns[sqlite_table] = []
                        primary_keys[sqlite_table] = []
                    table = table_lookup[_key(sqlite_table)]
                    info_rows = connection.execute(
                        f"PRAGMA table_info({_quote_identifier(sqlite_table)})"
                    ).fetchall()
                    pragma_primary_keys: list[tuple[int, str]] = []
                    for row in info_rows:
                        column = str(row[1])
                        if _key(column) not in {_key(c) for c in columns[table]}:
                            columns[table].append(column)
                        if int(row[5] or 0) > 0:
                            pragma_primary_keys.append((int(row[5]), column))
                    if pragma_primary_keys:
                        primary_keys[table] = [
                            column for _, column in sorted(pragma_primary_keys)
                        ]

                for sqlite_table in sqlite_tables:
                    from_table = table_lookup[_key(sqlite_table)]
                    pragma_rows = connection.execute(
                        f"PRAGMA foreign_key_list({_quote_identifier(sqlite_table)})"
                    ).fetchall()
                    for row in pragma_rows:
                        to_table = table_lookup.get(_key(str(row[2])))
                        from_column = str(row[3]) if row[3] is not None else None
                        to_column = str(row[4]) if row[4] is not None else None
                        if to_table is None or from_column is None:
                            continue
                        canonical_from = next(
                            (
                                column
                                for column in columns[from_table]
                                if _key(column) == _key(from_column)
                            ),
                            None,
                        )
                        if canonical_from is None:
                            continue
                        if to_column is None:
                            # SQLite permits an omitted target column for a reference
                            # to the complete target PK.  It is unambiguous only here.
                            if len(primary_keys.get(to_table, ())) != 1:
                                continue
                            canonical_to = primary_keys[to_table][0]
                        else:
                            canonical_to = next(
                                (
                                    column
                                    for column in columns[to_table]
                                    if _key(column) == _key(to_column)
                                ),
                                None,
                            )
                        if canonical_to is None:
                            continue
                        add_edge(
                            from_table,
                            canonical_from,
                            to_table,
                            canonical_to,
                            "sqlite_pragma",
                        )

        edges = [
            ForeignKeyEdge(
                from_table,
                from_column,
                to_table,
                to_column,
                tuple(sorted(sources)),
            )
            for (
                from_table,
                from_column,
                to_table,
                to_column,
            ), sources in edge_sources.items()
        ]
        return DatabaseSchemaGraph(
            db_id,
            table_names,
            columns,
            primary_keys,
            edges,
        )
