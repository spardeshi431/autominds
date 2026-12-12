"""Prompt templates: `prompts/<name>.md`, rendered with Jinja2 in strict mode.

A process reads the prompts folder once and keeps those texts: code and prompts change
together, and a `git pull` while a run is live would otherwise pair the running code with
newer templates (a variable the old code does not pass is an UndefinedError mid-run).
Restart the server to pick up prompt edits, as for code edits.
"""
from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, StrictUndefined

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

_env = Environment(undefined=StrictUndefined, keep_trailing_newline=True, autoescape=False)
_TEXTS: dict[Path, dict[str, str]] = {}


def _texts() -> dict[str, str]:
    texts = _TEXTS.get(PROMPTS_DIR)
    if texts is None:
        texts = _TEXTS[PROMPTS_DIR] = {p.name: p.read_text(encoding="utf-8")
                                       for p in PROMPTS_DIR.glob("*.md")}
    return texts


def all_prompt_texts() -> dict[str, str]:
    """Every prompt template as this process first read it, by file name."""
    return dict(_texts())


def prompt_text(filename: str) -> str:
    """prompts/<filename> as this process first read it."""
    try:
        return _texts()[filename]
    except KeyError:
        raise FileNotFoundError(PROMPTS_DIR / filename) from None


def render(name: str, **vars) -> str:
    """Render prompts/<name>.md. A missing variable raises jinja2.UndefinedError."""
    return _env.from_string(prompt_text(f"{name}.md")).render(**vars)


_texts()  # read at import, which is server start
