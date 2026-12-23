from __future__ import annotations

from pathlib import Path


def api_trace_files(directory: Path) -> list[Path]:
    """Include both parts when an older run resumes with JSONL-only logging."""
    return [path for name in ("api_trace.json", "api_trace.jsonl")
            if (path := directory / name).is_file()]
