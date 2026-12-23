"""Load LLM prompt templates from Markdown resources."""

import os
from pathlib import Path

_PROMPT_DIR = Path(__file__).resolve().parent


def prompt_path(filename: str) -> Path:
    return _PROMPT_DIR / filename


def spider_decomposer_prompt_path() -> Path:
    """Resolve the Spider template, with relative overrides based on the working directory."""
    override = os.environ.get("SPIDER_DECOMPOSER_PROMPT")
    return Path(override).expanduser().resolve() if override else prompt_path("spider/decomposer.md")


def load_prompt(filename: str) -> str:
    """Return a UTF-8 prompt template without altering its whitespace."""
    return prompt_path(filename).read_text(encoding="utf-8")
