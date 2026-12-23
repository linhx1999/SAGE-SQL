"""Ground BIRD coded predicates in question evidence and the column dictionary."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
import csv
from functools import lru_cache
import io
from pathlib import Path
import re


_IDENTIFIER = r'''(?:`[^`]+`|"[^"]+"|\[[^\]]+\]|[A-Za-z_]\w*)'''
_ASSIGNMENT = re.compile(
    rf"(?<![\w.])(?P<column>{_IDENTIFIER}(?:\s*\.\s*{_IDENTIFIER})?)\s*=\s*"
    r"""(?P<value>'(?:''|[^'])*'|"(?:""|[^"])*"|[+-]?\d+(?:\.\d+)?\b)"""
)
# Only recognize dictionaries with multiple labelled entries. Keep the source
# text intact when displaying them, including codes with punctuation.
_ENTRY = re.compile(
    r"""(?:^|[;\n]|(?<=\)))\s*[·•\x95]?\s*"""
    r"""(?P<code>'[^'\n]+'|"[^"\n]+"|[\w+.-]+)\s*"""
    r"""(?:[:：=]|\s+(?:stands for|means|represents)\b)\s*""",
    re.IGNORECASE,
)
_COMMON_WORDS = frozenset(
    "the and for are has have that this with from which who what how does their not".split()
)
_DEFINITION = r"(?:stands? for|means?|refers? to|represents?|indicates?)"
_BEFORE_VALUE = re.compile(r"\b" + _DEFINITION + r"\s*$", re.IGNORECASE)
_AFTER_VALUE = re.compile(r"\s*" + _DEFINITION + r"\b", re.IGNORECASE)
_CLAUSE_END = re.compile(r"[;,\n.]")
_QUALIFIER = re.compile(r"\s+(?:and|but|with)\s+|\s*\(", re.IGNORECASE)
_IDENTIFIER_QUOTES = str.maketrans("", "", '`[]"')
_MAX_DICTIONARY_CHARS = 2048


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[^\W\d_]{3,}(?:-[^\W\d_]+)*", text.casefold())) - _COMMON_WORDS


def _primary_meaning(description: str) -> str:
    """Keep the category before qualifiers, e.g. 'running contract, client in debt'."""
    clause = _CLAUSE_END.split(description, maxsplit=1)[0]
    meaning = _QUALIFIER.split(clause, maxsplit=1)[0]
    return " ".join(meaning.casefold().strip(" \t:'\"").split())


def _mentions_schema_name(terms: set[str], table: str, column: str) -> bool:
    names = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", f"{table} {column}")
    return any(name in terms or name + "s" in terms or name.removesuffix("s") in terms
               for name in _terms(names))


@lru_cache(maxsize=256)
def _table_codebooks(path: Path) -> dict[str, tuple[str, frozenset[str]]]:
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    try:
        rows = list(csv.DictReader(io.StringIO(text, newline="")))
    except csv.Error:
        return {}
    codebooks = {}
    for row in rows:
        column = (row.get("original_column_name") or "").strip()
        description = (row.get("value_description") or "").strip()
        entries = list(_ENTRY.finditer(description))
        if not column or len(entries) < 2:
            continue
        meanings: dict[str, set[str]] = defaultdict(set)
        for i, match in enumerate(entries):
            end = entries[i + 1].start() if i + 1 < len(entries) else len(description)
            code = match["code"].strip("'\"")
            meaning = _primary_meaning(description[match.end():end])
            if meaning:
                meanings[meaning].add(code)
        # Only a category shared by multiple codes can need a multi-value filter.
        # Words common to every category (e.g. "contract") do not identify one.
        counts = Counter(word for meaning in meanings for word in _terms(meaning))
        shared = frozenset(
            word
            for meaning, codes in meanings.items() if len(codes) > 1
            for word in _terms(meaning) if counts[word] < len(meanings)
        )
        codebooks[column] = (description, shared)
    return codebooks


def _evidence_codes(evidence: str) -> tuple[set[str], dict[str, list[str]]]:
    assigned_columns: set[str] = set()
    meanings: dict[str, dict[str, list[str]]] = defaultdict(dict)
    for match in _ASSIGNMENT.finditer(evidence):
        column = re.sub(r"\s*\.\s*", ".", match["column"]).translate(_IDENTIFIER_QUOTES).casefold()
        literal = match["value"]
        if literal.startswith('"'):
            literal = "'" + literal[1:-1].replace('""', '"').replace("'", "''") + "'"
        assigned_columns.add(column)
        before, after = evidence[:match.start()], evidence[match.end():]
        if cue := _AFTER_VALUE.match(after):
            meaning = _primary_meaning(after[cue.end():])
        elif cue := _BEFORE_VALUE.search(before):
            meaning = _primary_meaning(_CLAUSE_END.split(before[:cue.start()])[-1])
        else:
            continue
        if meaning and _terms(meaning):
            values = meanings[column].setdefault(meaning, [])
            if literal not in values:
                values.append(literal)
    notes: dict[str, list[str]] = defaultdict(list)
    for column, groups in meanings.items():
        for meaning, values in groups.items():
            if len(values) > 1:
                notes[column].append(f"- Evidence uses '{meaning}' for {column} values {', '.join(values)}.")
    return assigned_columns, notes


def coded_filter_notes(
    database_dir: Path | None,
    schema: Mapping[str, Collection[str]],
    question: str,
    evidence: str,
) -> str:
    """Show whole code definitions for a selected field when several codes can matter."""
    assigned_columns, groups = _evidence_codes(evidence)
    lines = [line for field_notes in groups.values() for line in field_notes]
    if database_dir is not None:
        terms = _terms(question)
        column_counts = Counter(name.casefold() for columns in schema.values() for name in columns)
        remaining = _MAX_DICTIONARY_CHARS
        for table, columns in schema.items():
            selected = {item.casefold() for item in columns}
            books = _table_codebooks(database_dir / "database_description" / f"{table}.csv")
            for column, (description, shared) in books.items():
                name = column.casefold()
                if name not in selected:
                    continue
                field = f"{table}.{name}".casefold()
                evidence_field = field if field in assigned_columns else name
                defined = evidence_field in groups and (evidence_field == field or column_counts[name] == 1)
                # A word such as "positive" can describe several unrelated tests.
                # Without a field assignment, ground both the field and the category.
                named_category = (evidence_field not in assigned_columns and not terms.isdisjoint(shared)
                                  and _mentions_schema_name(terms, table, column))
                if defined or named_category:
                    line = f"- {table}.`{column}` value definitions: {description}"
                    # Omitting a whole optional dictionary preserves the meaning of
                    # a code set when the remaining space cannot hold all its entries.
                    if len(line) + 1 <= remaining:
                        lines.append(line)
                        remaining -= len(line) + 1
    if not lines:
        return ""
    return (
        "Coded filters\n"
        + "\n".join(lines)
        + "\nFor each requested condition, identify all qualifying codes from the question "
          "and Evidence before writing its predicate. Keep comparison groups separate "
          "and preserve qualifiers and negation."
    )
