"""Prompt templates: `prompts/<name>.md`, rendered with Jinja2 in strict mode."""
from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, StrictUndefined

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

_env = Environment(undefined=StrictUndefined, keep_trailing_newline=True, autoescape=False)


def render(name: str, **vars) -> str:
    """Render prompts/<name>.md. A missing variable raises jinja2.UndefinedError."""
    text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    return _env.from_string(text).render(**vars)
