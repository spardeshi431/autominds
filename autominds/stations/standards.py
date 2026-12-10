"""Standards: condense uploaded standards docs into a short checklist the reviewer enforces."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel

from autominds.events import EventType
from autominds.prompts import PROMPTS_DIR, render
from autominds.stations.base import RunContext

AGENT = "standards"
DOC_CHARS = 30_000
TOTAL_CHARS = 60_000  # all docs together: several large ones must not overflow the context
_TOPICS = (
    ("ui", lambda t: t in {"ui", "brand", "frontend"}),
    ("api", lambda t: t in {"api", "rest", "backend"}),
    ("testing", lambda t: t.startswith("test")),
)


class SkillDoc(BaseModel):
    topic: str
    title: str
    path: str


@dataclass
class StandardsResult:
    checklist: str
    skills: list[SkillDoc] = field(default_factory=list)


def _read_doc(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader

        return "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    return path.read_text(encoding="utf-8", errors="replace")


def _topic(path: Path, text: str) -> str:
    headings = " ".join(ln for ln in text.splitlines() if ln.lstrip().startswith("#"))
    tokens = set(re.findall(r"[a-z]+", f"{path.stem} {headings[:500]}".lower()))
    for topic, match in _TOPICS:
        if any(match(t) for t in tokens):
            return topic
    return "general"


def run_standards(ctx: RunContext, docs: list[Path]) -> StandardsResult:
    ctx.agent(AGENT, "working", "building standards checklist")
    if not docs:
        checklist = (PROMPTS_DIR / "default_standards.md").read_text(encoding="utf-8")
        skills: list[SkillDoc] = []
    else:
        texts = []
        for p in docs:
            try:
                texts.append((p, _read_doc(p)))
            except Exception as exc:  # noqa: BLE001 - one bad doc must not stop the station
                ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                             f"could not read {p.name}; skipped", doc=p.name, error=str(exc))
        skills = [SkillDoc(topic=_topic(p, t), title=p.stem, path=str(p)) for p, t in texts]
        digest = hashlib.sha256("\n\x00".join(t for _, t in texts).encode()).hexdigest()
        cache = ctx.cfg.factory.data_dir / "standards-cache" / f"{digest}.md"
        if cache.exists():
            checklist = cache.read_text(encoding="utf-8")
        else:
            share = max(1000, min(DOC_CHARS, TOTAL_CHARS // max(1, len(texts))))
            body = "\n\n".join(f"## {p.name}\n{t[:share]}" for p, t in texts)
            checklist = ctx.llm.text(
                agent=AGENT, messages=[{"role": "user", "content": render("standards", docs=body)}],
                prompt_name="standards")
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(checklist, encoding="utf-8")
    ctx.write_artifact("standards_checklist.md", checklist)
    ctx.write_artifact("skills_index.json", json.dumps([s.model_dump() for s in skills], indent=2))
    ctx.agent(AGENT, "idle", "")
    return StandardsResult(checklist=checklist, skills=skills)
