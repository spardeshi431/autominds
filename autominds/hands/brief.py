"""The developer task brief: everything the hands need to implement one task."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from autominds.artifacts import ContractItem, PlanTask, Spec
from autominds.prompts import prompt_text, render
from autominds.stations.base import RunContext
from autominds.stations.standards import SkillDoc
from autominds.workspace.detect import Commands
from autominds.workspace.repomap import RepoMap

MAX_FILE_LINES = 400
MAX_FILES_CHARS = 40_000
MAX_FAILURE_CHARS = 6_000
MAX_RULES = 10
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
    typecheck_cmd: str | None = None
    # the run's database connection (DATABASE_URL, PG*): set in the hands' environment, not shown
    env: dict[str, str] = field(default_factory=dict)
    # rules for coding agents that a UI kit ships in its package (agents/llms.txt), repo-relative
    ui_rules: list[str] = field(default_factory=list)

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
    text = _read_optional(ctx, "standards_checklist.md")
    if text is None:
        text = prompt_text("default_standards.md")
    return _rules(text)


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


_GO_JSON = re.compile(r"(\bgo\s+test\b[^|;&]*?)\s+-json\b")


def _commands(ctx: RunContext) -> Commands | None:
    raw = _read_optional(ctx, "commands.json")
    return Commands.model_validate_json(raw) if raw else None


def _test_cmd(ctx: RunContext) -> str | None:
    """The test command as the developer should run it: the gate parses `go test -json`, but a
    developer reading JSON events spends tokens and misses the failures."""
    commands = _commands(ctx)
    cmd = commands.test if commands else None
    return _GO_JSON.sub(r"\1", cmd) if cmd else cmd


def _files(ctx: RunContext, task: PlanTask) -> dict[str, str]:
    out: dict[str, str] = {}
    budget = MAX_FILES_CHARS
    for p in task.files:
        if budget <= 0:
            break
        try:
            text = (ctx.workdir / p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = "\n".join(text.splitlines()[:MAX_FILE_LINES])[:budget]
        budget -= len(text)
        out[p] = text
    return out


# where an installed package's rules for coding agents live: the package root, scoped or not, in
# the repo's node_modules or a workspace package's (pnpm links each package's own dependencies)
UI_RULES_GLOBS = ("node_modules/*/agents/llms.txt", "node_modules/@*/*/agents/llms.txt",
                  "*/node_modules/@*/*/agents/llms.txt", "*/*/node_modules/@*/*/agents/llms.txt",
                  "*/node_modules/*/agents/llms.txt", "*/*/node_modules/*/agents/llms.txt")
UI_RULES_MAX = 3


def ui_rules(repo: Path) -> list[str]:
    """Repo-relative paths of `agents/llms.txt` files shipped by installed packages (a UI kit's
    rules for agents), one per package."""
    found: dict[str, str] = {}
    for pattern in UI_RULES_GLOBS:
        for path in sorted(repo.glob(pattern)):
            package = "/".join(path.parts[-4:-2]) if path.parts[-4].startswith("@") \
                else path.parts[-3]
            if package not in found and path.is_file():
                found[package] = path.relative_to(repo).as_posix()
    return list(found.values())[:UI_RULES_MAX]


def _repo_excerpt(task: PlanTask, repo_map: RepoMap) -> str:
    terms = [*_words(task.title), *_words(task.goal), *task.files]
    by_path = {f.path: f for f in repo_map.files}
    lines = []
    for path in repo_map.relevant(terms):
        f = by_path[path]
        lines.append(f"{f.path} ({f.lang}, {f.lines} lines): {', '.join(f.symbols)}".rstrip(": "))
    return "\n".join(lines)


def build_brief(ctx: RunContext, task: PlanTask, spec: Spec, repo_map: RepoMap,
                failure: str | None = None, review_items: list[str] | None = None) -> TaskBrief:
    ac = {a.id: a.text for a in spec.acceptance}
    return TaskBrief(
        run_id=ctx.run_id, task_id=task.id, title=task.title, goal=task.goal,
        acceptance=[f"{i}: {ac[i]}" for i in task.acceptance if i in ac],
        contract=[c for c in spec.contract if c.id in task.contract_items],
        files=_files(ctx, task), repo_map_excerpt=_repo_excerpt(task, repo_map),
        standards_rules=_standards(ctx), skills=_skills(ctx, task), test_cmd=_test_cmd(ctx),
        failure=failure[-MAX_FAILURE_CHARS:] if failure else None,
        review_items=list(review_items or []),
        typecheck_cmd=(c := _commands(ctx)) and c.typecheck,
        env=dict(getattr(ctx.shell, "repo_env", None) or {}),
        ui_rules=ui_rules(ctx.workdir) if ctx.workdir.is_dir() else [],
    )
