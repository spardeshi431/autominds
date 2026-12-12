"""The developer task brief: everything the hands need to implement one task."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from pydantic import ValidationError

from autominds.artifacts import ContractItem, PlanTask, Spec
from autominds.prompts import PROMPTS_DIR, render
from autominds.stations.base import RunContext
from autominds.stations.standards import REPO_HEADING, SkillDoc, repo_rules
from autominds.workspace.detect import Commands
from autominds.workspace.repomap import RepoMap

# the hands read files themselves: inline only the start of the few most relevant ones
MAX_FILE_LINES = 400
MAX_FILES_CHARS = 12_000
MAX_INLINE_FILES = 3
MAX_FAILURE_CHARS = 6_000
MAX_RULES = 10  # standards rules besides the repo's own, which are always all included
MAX_DECISIONS = 12
_RULE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+(.*\S)")


@dataclass
class TaskBrief:
    run_id: str
    task_id: int
    title: str
    goal: str
    acceptance: list[str]
    contract: list[ContractItem]
    files: dict[str, str]
    repo_map_excerpt: str
    standards_rules: list[str]
    skills: list[SkillDoc]
    test_cmd: str | None
    failure: str | None
    review_items: list[str] = field(default_factory=list)
    repo_rules: list[str] = field(default_factory=list)  # every invariant, verbatim
    commands: dict[str, str] = field(default_factory=dict)  # install/build/test/lint/run
    requirements: list[str] = field(default_factory=list)  # those this task's ACs deliver
    decisions: list[str] = field(default_factory=list)  # the spec's assumptions and answers
    other_files: list[str] = field(default_factory=list)  # planned files not inlined
    new_files: list[str] = field(default_factory=list)

    def render(self) -> str:
        return render("developer_brief", b=self).strip() + "\n"

    def to_json(self) -> dict:
        return {
            "run_id": self.run_id, "task_id": self.task_id, "title": self.title,
            "goal": self.goal, "acceptance": self.acceptance,
            "contract": [c.model_dump() for c in self.contract], "files": self.files,
            "repo_map_excerpt": self.repo_map_excerpt, "standards_rules": self.standards_rules,
            "skills": [s.model_dump() for s in self.skills], "test_cmd": self.test_cmd,
            "failure": self.failure, "review_items": self.review_items,
            # the newer fields only when set: a brief without them reads as it always did
            **{k: v for k, v in (("repo_rules", self.repo_rules), ("commands", self.commands),
                                 ("requirements", self.requirements),
                                 ("decisions", self.decisions), ("other_files", self.other_files),
                                 ("new_files", self.new_files)) if v},
        }


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", text.lower()) if w]


def _rules(text: str) -> list[str]:
    found = (m.group(1) for ln in text.splitlines() if (m := _RULE.match(ln)))
    return list(found)[:MAX_RULES]


def _read_optional(ctx: RunContext, name: str) -> str | None:
    try:
        return ctx.read_artifact(name)
    except FileNotFoundError:
        return None


def _standards(ctx: RunContext) -> list[str]:
    """The checklist's first rules besides the repo's own (those come whole in repo_rules)."""
    text = _read_optional(ctx, "standards_checklist.md")
    if text is None:
        text = (PROMPTS_DIR / "default_standards.md").read_text(encoding="utf-8")
    kept, skipping = [], False
    for ln in text.splitlines():
        if ln.startswith("## "):
            skipping = ln[3:].strip() == REPO_HEADING
        elif not skipping:
            kept.append(ln)
    return _rules("\n".join(kept))


def _skills(ctx: RunContext, task: PlanTask) -> list[SkillDoc]:
    raw = _read_optional(ctx, "skills_index.json")
    if raw is None:
        return []
    wanted = {task.kind.lower(), *_words(task.title)}
    try:
        docs = [SkillDoc(**d) for d in json.loads(raw)]
    except (ValueError, TypeError, ValidationError) as e:
        ctx.bus.emit(ctx.run_id, "error", "developer", f"unreadable skills_index.json: {e}",
                     task_id=task.id)
        return []
    return [d for d in docs if d.topic.lower() in wanted]


def _commands(ctx: RunContext) -> Commands | None:
    raw = _read_optional(ctx, "commands.json")
    try:
        return Commands.model_validate_json(raw) if raw else None
    except ValidationError:
        return None


def _command_lines(commands: Commands | None) -> dict[str, str]:
    if commands is None:
        return {}
    # the test command has its own line in the brief
    out = {k: v for k in ("install", "build", "lint", "run") if (v := getattr(commands, k))}
    for c in commands.components:
        out.update({f"{k} ({c.dir})": v for k in ("test", "lint", "build", "run")
                    if (v := getattr(c, k))})
    return out


def _files(ctx: RunContext, task: PlanTask) -> tuple[dict[str, str], list[str]]:
    """(inlined, the rest): the start of the first few existing planned files, within budget."""
    out: dict[str, str] = {}
    rest: list[str] = []
    budget = MAX_FILES_CHARS
    for p in task.files:
        if budget <= 0 or len(out) >= MAX_INLINE_FILES:
            rest.append(p)
            continue
        try:
            text = (ctx.workdir / p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = "\n".join(text.splitlines()[:MAX_FILE_LINES])[:budget]
        budget -= len(text)
        out[p] = text
    return out, rest


def _repo_excerpt(task: PlanTask, repo_map: RepoMap) -> str:
    terms = [*_words(task.title), *_words(task.goal), *task.files]
    by_path = {f.path: f for f in repo_map.files}
    lines = []
    for path in repo_map.relevant(terms):
        f = by_path[path]
        lines.append(f"{f.path} ({f.lang}, {f.lines} lines): {', '.join(f.symbols)}".rstrip(": "))
    return "\n".join(lines)


def _requirements(spec: Spec, task: PlanTask) -> list[str]:
    acs = set(task.acceptance)
    return [f"{r.id} [{r.surface or 'other'}; verify: {r.verify or 'test'}]: {r.text}"
            for r in spec.requirements if acs & set(r.ac)]


def build_brief(ctx: RunContext, task: PlanTask, spec: Spec, repo_map: RepoMap,
                failure: str | None = None, review_items: list[str] | None = None) -> TaskBrief:
    ac = {a.id: a.text for a in spec.acceptance}
    commands = _commands(ctx)
    files, other_files = _files(ctx, task)
    return TaskBrief(
        run_id=ctx.run_id, task_id=task.id, title=task.title, goal=task.goal,
        acceptance=[f"{i}: {ac[i]}" for i in task.acceptance if i in ac],
        contract=[c for c in spec.contract if c.id in task.contract_items],
        files=files, repo_map_excerpt=_repo_excerpt(task, repo_map),
        standards_rules=_standards(ctx), skills=_skills(ctx, task),
        test_cmd=commands.test if commands else None,
        failure=failure[-MAX_FAILURE_CHARS:] if failure else None,
        review_items=list(review_items or []),
        repo_rules=[f"[{r.source}] {r.text}" for r in repo_rules(ctx)],
        commands=_command_lines(commands), requirements=_requirements(spec, task),
        decisions=spec.assumptions[:MAX_DECISIONS],
        other_files=other_files, new_files=list(task.new_files),
    )
