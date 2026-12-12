"""Standards: the reviewer's checklist, built deterministically (no model call).

The checklist is, deduplicated and in this order: the repo's own rules and invariants (found
by the scout, repo_rules.json), the rules of the uploaded standards documents (their list
items and normative sentences, verbatim), then the factory defaults.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ValidationError

from autominds.events import EventType
from autominds.prompts import PROMPTS_DIR
from autominds.stations.base import RunContext
from autominds.workspace.repodocs import Rule, clean, norm, normative, units

AGENT = "standards"
DOC_RULES = 25  # per uploaded document
MAX_DOC_RULES = 60  # all uploaded documents together
REPO_HEADING = "Repo rules (verbatim from the repo's own docs; never break these)"
_TOPICS = (
    ("ui", lambda t: t in {"ui", "brand", "frontend"}),
    ("api", lambda t: t in {"api", "rest", "backend"}),
    ("testing", lambda t: t.startswith("test")),
)
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*\S)")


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


def repo_rules(ctx: RunContext) -> list[Rule]:
    """The scout's repo_rules.json; empty when the scout found none (or predates it)."""
    try:
        return [Rule.model_validate(r) for r in json.loads(ctx.read_artifact("repo_rules.json"))]
    except (FileNotFoundError, ValueError, TypeError, ValidationError):
        return []


def doc_rules(text: str, limit: int = DOC_RULES) -> list[str]:
    """A standards document's rules, verbatim: its list items and normative sentences."""
    out = [clean(u) for u, item in units(text) if len(u) >= 8 and (item or normative(u))]
    return out[:limit]


def default_rules() -> list[str]:
    text = (PROMPTS_DIR / "default_standards.md").read_text(encoding="utf-8")
    return [m.group(1) for ln in text.splitlines() if (m := _NUMBERED.match(ln))]


def build_checklist(rules: list[Rule], docs: list[tuple[Path, str]],
                    defaults: list[str]) -> str:
    seen: set[str] = set()
    n = 0
    out = ["# Standards checklist"]

    def section(title: str, items: list[str]) -> None:
        nonlocal n
        fresh = []
        for item in items:
            key = norm(re.sub(r"^\[[^\]]+\]\s*", "", item))
            if key and key not in seen:
                seen.add(key)
                fresh.append(item)
        if fresh:
            out.extend(["", f"## {title}"])
            for item in fresh:
                n += 1
                out.append(f"{n}. {item}")

    section(REPO_HEADING, [f"[{r.source}] {r.text}" for r in rules])
    share = min(DOC_RULES, max(1, MAX_DOC_RULES // max(1, len(docs))))  # every doc a share
    uploaded = [f"[{p.name}] {r}" for p, text in docs for r in doc_rules(text, share)]
    section("Uploaded standards", uploaded)
    section("Defaults", defaults)
    return "\n".join(out) + "\n"


def run_standards(ctx: RunContext, docs: list[Path]) -> StandardsResult:
    ctx.agent(AGENT, "working", "building standards checklist")
    texts = []
    for p in docs:
        try:
            texts.append((p, _read_doc(p)))
        except Exception as exc:  # noqa: BLE001 - one bad doc must not stop the station
            ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                         f"could not read {p.name}; skipped", doc=p.name, error=str(exc))
    skills = [SkillDoc(topic=_topic(p, t), title=p.stem, path=str(p)) for p, t in texts]
    rules = repo_rules(ctx)
    if rules or texts:
        checklist = build_checklist(rules, texts, default_rules())
    else:  # nothing repo-specific: the defaults, as written
        checklist = (PROMPTS_DIR / "default_standards.md").read_text(encoding="utf-8")
    ctx.write_artifact("standards_checklist.md", checklist)
    ctx.write_artifact("skills_index.json", json.dumps([s.model_dump() for s in skills], indent=2))
    ctx.agent(AGENT, "idle", "")
    return StandardsResult(checklist=checklist, skills=skills)
