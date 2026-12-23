"""JSON object extraction for model stages with structured output."""
from __future__ import annotations

import json
import re

JSON_MAX_RETRIES = 3
FORMAT_REMINDER = (
    "\n\nFollow the original task instructions and ensure the final JSON "
    "is one complete, valid JSON object."
)
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
_ANSWER_HEADING = re.compile(r"(?:#{1,6}\s+)?(?:final\s+)?(?:answer|output)\s*(?::\s*(.*))?", re.I)


class InvalidJSONObject(ValueError):
    """The final answer does not contain a usable JSON object."""


def _answer_payload(text: str) -> str:
    fence = None
    language = ""
    lines: list[str] = []
    last_answer = None
    for line in text.split("\n"):
        if fence is None and (heading := _ANSWER_HEADING.fullmatch(line.strip())):
            # An example above this heading cannot serve as the final answer.
            last_answer = None
            lines.clear()
            line = heading[1] or ""

        marker = _FENCE.fullmatch(line.strip())
        if fence is not None and marker and marker[1].startswith(fence) and not marker[2]:
            if language in ("", "json"):
                last_answer = "\n".join(lines)
            fence = None
            lines.clear()
        elif fence is None and marker:
            fence, language = marker.groups()
            language = language.strip().lower()
            lines.clear()
        else:
            lines.append(line)

    if fence is not None:
        raise InvalidJSONObject("Unclosed Markdown code block")

    tail = "\n".join(lines).strip()
    if last_answer is not None:
        # A bare answer can follow an example. Ignore brackets in trailing prose.
        start = re.search(r"^[ \t]*[\[{]", tail, re.M)
        return tail[start.start():] if start else last_answer

    # Introductory prose may refer to a column as [table.column]. Skip complete
    # inline references, but keep the first delimiter of an actual JSON value.
    for token in re.finditer(r"\[[^\[\]{}\n]*\]|[\[{]", tail):
        if token.start() == 0 or token[0] in ("[", "{"):
            return tail[token.start():]
    return tail


def parse_object(answer: str) -> dict:
    payload = _answer_payload(answer)
    try:
        obj = json.loads(payload)
    except ValueError as exc:
        raise InvalidJSONObject(f"Invalid JSON object: {exc}") from exc
    if not isinstance(obj, dict):
        raise InvalidJSONObject(f"Expected JSON object, got {type(obj).__name__}")
    return obj
