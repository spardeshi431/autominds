"""Planner: spec -> validated, ordered task list; replan on change requests."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

from autominds.artifacts import Plan, PlanTask, Requirement, Spec
from autominds.config import Limits
from autominds.events import EventType
from autominds.prompts import render
from autominds.stations.base import RunContext
from autominds.workspace.repomap import _LANG, ASSET_LANG, RepoMap
from autominds.workspace.testdiff import is_test_file

AGENT = "planner"
MAX_REASKS = 2


class PlanInvalid(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("invalid plan: " + "; ".join(errors))
        self.errors = errors


def _norm(p: str) -> str:
    while p.startswith("./"):
        p = p[2:]
    return p


def changed_items(old: Spec, new: Spec) -> tuple[list[str], list[str]]:
    """(AC ids, contract ids) that a change request added or changed: new ids, or a different
    text (AC) / kind, value or detail (contract). Removed ACs are not listed (removed_acs)."""
    old_ac = {a.id: a for a in old.acceptance}
    acs = [a.id for a in new.active_acs()
           if a.id not in old_ac or old_ac[a.id].text != a.text
           or old_ac[a.id].status == "removed"]
    old_c = {c.id: c for c in old.contract}
    contract = [c.id for c in new.contract
                if c.id not in old_c
                or (old_c[c.id].kind, old_c[c.id].value, old_c[c.id].detail)
                != (c.kind, c.value, c.detail)]
    return acs, contract


def removed_acs(old: Spec, new: Spec) -> list[str]:
    """ACs active in `old` that `new` removed (marked removed, or dropped altogether)."""
    active = {a.id for a in new.active_acs()}
    return [a.id for a in old.active_acs() if a.id not in active]


# ------------------------------------------------------------------ requirement surfaces

_UI_EXT = {*ASSET_LANG, ".vue", ".svelte", ".jsx", ".tsx"}
_UI_DIRS = {"web", "ui", "frontend", "client", "static", "public", "templates", "template",
            "views", "components", "pages", "assets", "www", "site", "app"}
_SOURCE_EXT = set(_LANG) | {".c", ".cc", ".cpp", ".h", ".cs", ".php", ".scala", ".swift",
                            ".ex", ".exs", ".sh", ".sql"}
_DATA_EXT = {".sql", ".json", ".yaml", ".yml", ".csv", ".toml", ".xml", ".parquet", ".avro"}
_DATA_DIRS = {"migrations", "migration", "schema", "schemas", "db", "data", "models", "sql"}
_INFRA_EXT = {".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".json", ".tf", ".hcl", ".env",
              ".sh", ".properties", ".xml", ".mod", ".gradle", ".kts"}
_INFRA_NAMES = {"dockerfile", "makefile", "procfile", "docker-compose.yml", "go.mod",
                "package.json", "pyproject.toml", "pom.xml", "requirements.txt", "setup.py",
                "setup.cfg", "justfile", "taskfile.yml"}
_INFRA_DIRS = {".github", "deploy", "deployment", "infra", "k8s", "helm", "charts", "terraform",
               "ops", "config", "configs", ".circleci", "ci", "scripts"}
_DOC_EXT = {".md", ".rst", ".txt", ".adoc", ".markdown"}


def _ui_dirs(repo_map: RepoMap | None) -> set[str]:
    """Folders that already hold the repo's web assets and templates (a Go embed's folder)."""
    if repo_map is None:
        return set()
    dirs = {str(PurePosixPath(a).parent) for a in repo_map.assets()}
    for e in repo_map.embeds:
        folder, _, pattern = e.partition(": ")
        dirs.add(str(PurePosixPath(folder) / pattern.split()[0].split("*")[0].rstrip("/")))
    return {d for d in dirs if d not in {"", "."}}


def touches_surface(path: str, surface: str, ui_dirs: set[str] = frozenset()) -> bool | None:
    """Whether a file plausibly belongs to a requirement's surface; None when the surface is
    unknown or `other` (no check)."""
    p = PurePosixPath(_norm(path))
    ext, name = p.suffix.lower(), p.name.lower()
    parts = {x.lower() for x in p.parts[:-1]}
    source = ext in _SOURCE_EXT
    if surface == "ui":
        return (ext in _UI_EXT
                or (ext in {".js", ".ts", ".mjs"} and bool(parts & _UI_DIRS))
                or any(str(p).startswith(f"{d}/") for d in ui_dirs))
    if surface in {"http_api", "cli", "library"}:
        return source and not is_test_file(str(p))
    if surface == "job":
        return source or ext in _INFRA_EXT or name in _INFRA_NAMES
    if surface == "data":
        return source or ext in _DATA_EXT or bool(parts & _DATA_DIRS)
    if surface == "infra":
        return (ext in _INFRA_EXT or name in _INFRA_NAMES or name.startswith(("dockerfile", ".env"))
                or bool(parts & _INFRA_DIRS))
    if surface == "docs":
        return ext in _DOC_EXT or bool(parts & {"docs", "doc"})
    if surface == "tests":
        return is_test_file(str(p)) or source
    return None


_SURFACE_HINT = {
    "ui": "pages, templates, styles or components (e.g. .html, .css, .tsx, .vue, templates/, "
          "static/)",
    "http_api": "source files with the handlers", "cli": "source files with the commands",
    "library": "source files", "job": "source or scheduler/config files",
    "data": "source, schema, migration or data files",
    "infra": "build, deploy or configuration files", "docs": "documentation files",
    "tests": "test files",
}


def _requirement_errors(r: Requirement, tasks: list[PlanTask], ui_dirs: set[str]) -> list[str]:
    acs = set(r.ac)
    covering = [t for t in tasks if acs & set(t.acceptance)]
    missing = sorted(acs - {a for t in tasks for a in t.acceptance})
    if missing:
        return [f"requirement {r.id} ({r.text[:80]!r}) is not delivered: {', '.join(missing)} "
                "has no task"]
    if touches_surface("x", r.surface, ui_dirs) is None or not covering:
        return []
    if any(touches_surface(f, r.surface, ui_dirs) for t in covering
           for f in [*t.files, *t.new_files]):
        return []
    ids = ", ".join(str(t.id) for t in covering)
    return [f"requirement {r.id} ({r.text[:80]!r}) is on the {r.surface} surface, but no task "
            f"covering its ACs (tasks {ids}) touches {_SURFACE_HINT[r.surface]}: add those files "
            "to a task's `files`/`new_files`, or add a task that builds them"]


def validate_plan(plan: Plan, spec: Spec, repo: Path, limits: Limits, greenfield: bool,
                  done_ids: set[int] = frozenset(), old_spec: Spec | None = None,
                  repo_map: RepoMap | None = None) -> list[str]:
    """With `done_ids` (a replan) only the remaining tasks count against the task limits, and
    with `old_spec` every added or changed AC and contract item needs a remaining task. Every
    requirement's ACs need tasks, and one of those tasks must touch files of the requirement's
    surface (no check for `other`)."""
    errors: list[str] = []
    tasks = plan.tasks
    remaining = [t for t in tasks if t.id not in done_ids]
    n = len(remaining)
    low = 0 if done_ids else limits.plan_min_tasks
    if not low <= n <= limits.plan_max_tasks:
        what = "remaining (not done) tasks" if done_ids else "tasks"
        errors.append(f"plan has {n} {what}; must be between {low} and {limits.plan_max_tasks}")
    prev = None
    seen: set[int] = set()
    all_ids = {t.id for t in tasks}
    known_ac = {a.id for a in spec.acceptance}
    known_c = {c.id for c in spec.contract}
    for t in tasks:
        if t.id in seen:
            errors.append(f"task id {t.id} is not unique")
        elif prev is not None and t.id <= prev:
            errors.append(f"task ids must be strictly increasing; {t.id} follows {prev}")
        seen.add(t.id)
        prev = t.id
        for ac in t.acceptance:
            if ac not in known_ac:
                errors.append(f"task {t.id} references unknown {ac}")
        for c in t.contract_items:
            if c not in known_c:
                errors.append(f"task {t.id} references unknown {c}")
        for d in t.depends_on:
            if d not in all_ids:
                errors.append(f"task {t.id} depends on unknown task {d}")
            elif d >= t.id:
                errors.append(f"task {t.id} depends on {d}, which is not an earlier task id")
        if not greenfield:  # a path that is not there yet is a new file, not an invalid plan
            new_files = [_norm(f) for f in t.new_files]
            files = []
            for f in t.files:
                if (repo / _norm(f)).exists():
                    files.append(f)
                elif _norm(f) not in new_files:
                    new_files.append(_norm(f))
            t.files, t.new_files = files, new_files
    covered_ac = {a for t in tasks for a in t.acceptance}
    covered_c = {c for t in tasks for c in t.contract_items}
    for ac in spec.active_acs():
        if ac.id not in covered_ac:
            errors.append(f"acceptance criterion {ac.id} is not covered by any task")
    for c in spec.contract:
        if c.id not in covered_c:
            errors.append(f"contract item {c.id} ({c.value}) is not assigned to any task")
    ui_dirs = _ui_dirs(repo_map)
    for r in spec.requirements:
        errors += _requirement_errors(r, tasks, ui_dirs)
    if old_spec is not None:
        acs, contract = changed_items(old_spec, spec)
        open_ac = {a for t in remaining for a in t.acceptance}
        open_c = {c for t in remaining for c in t.contract_items}
        for ac in acs:
            if ac not in open_ac:
                errors.append(f"{ac} was added or changed by the change request: a task that is "
                              "not done must cover it (add a follow-up task when a done task "
                              "covered it)")
        for c in contract:
            if c not in open_c:
                errors.append(f"contract item {c} was added or changed by the change request: a "
                              "task that is not done must cover it (add a follow-up task when a "
                              "done task covered it)")
    if greenfield and tasks and tasks[0].kind != "scaffold":
        errors.append("greenfield: task 1 must have kind scaffold")
    return errors


def _ask_validated(ctx: RunContext, agent_messages: list[dict], spec: Spec, greenfield: bool,
                   done_ids: set[int], fixup=None, old_spec: Spec | None = None,
                   prompt_name: str = "planner", repo_map: RepoMap | None = None) -> Plan:
    limits = ctx.cfg.factory.limits
    messages = list(agent_messages)
    errors: list[str] = []
    for attempt in range(MAX_REASKS + 1):
        plan = ctx.llm.json(agent=AGENT, messages=messages, schema=Plan,
                            prompt_name=prompt_name)
        if fixup:
            plan = fixup(plan)
        errors = validate_plan(plan, spec, ctx.workdir, limits, greenfield, done_ids, old_spec,
                               repo_map)
        if not errors:
            return plan
        if attempt < MAX_REASKS:
            messages = [*agent_messages,
                        {"role": "assistant", "content": plan.model_dump_json()},
                        {"role": "user", "content":
                         "The plan is invalid. Fix these errors and return the full plan as JSON:\n"
                         + "\n".join(errors)}]
    raise PlanInvalid(errors)


def _task_row(ctx: RunContext, t: PlanTask) -> None:
    ctx.db.insert("tasks", run_id=ctx.run_id, id=t.id, title=t.title, kind=t.kind, goal=t.goal,
                  spec_json=t.model_dump_json(), status="pending")


def run_planner(ctx: RunContext, spec: Spec, context_md: str, repo_map: RepoMap,
                greenfield: bool) -> Plan:
    ctx.agent(AGENT, "working", "planning")
    limits = ctx.cfg.factory.limits
    prompt = render("planner", spec_json=spec.model_dump_json(), context_md=context_md,
                    repo_map=repo_map.render(8000), greenfield=greenfield,
                    min_tasks=limits.plan_min_tasks, max_tasks=limits.plan_max_tasks,
                    schema=json.dumps(Plan.model_json_schema()))
    plan = _ask_validated(ctx, [{"role": "user", "content": prompt}], spec, greenfield, set(),
                          repo_map=repo_map)
    for t in plan.tasks:
        _task_row(ctx, t)
    ctx.write_artifact("plan.json", plan)
    ctx.write_artifact("plan.md", plan.to_markdown())
    ctx.agent(AGENT, "idle")
    return plan


def _spec_diff(old: Spec, new: Spec) -> str:
    old_ac = {a.id: a for a in old.acceptance}
    lines = []
    for a in new.acceptance:
        o = old_ac.get(a.id)
        if o is None:
            lines.append(f"+ {a.id}: {a.text}")
        elif o.text != a.text or o.status != a.status:
            lines.append(f"~ {a.id} [{a.status}]: {a.text}")
    new_ac = {a.id for a in new.acceptance}
    lines += [f"- {i} [deleted]: {old_ac[i].text}" for i in old_ac if i not in new_ac]
    old_c = {c.id: c for c in old.contract}
    for c in new.contract:
        o = old_c.get(c.id)
        detail = f" - {c.detail}" if c.detail else ""
        if o is None:
            lines.append(f"+ {c.id} [{c.kind}]: {c.value}{detail}")
        elif (o.kind, o.value, o.detail, o.ac) != (c.kind, c.value, c.detail, c.ac):
            lines.append(f"~ {c.id} [{c.kind}]: {c.value}{detail}")
    for cid in old_c.keys() - {c.id for c in new.contract}:
        lines.append(f"- {cid}: {old_c[cid].value}")
    old_r = {r.id: r for r in old.requirements}
    for r in new.requirements:
        o = old_r.get(r.id)
        if o is None or (o.text, o.ac, o.surface) != (r.text, r.ac, r.surface):
            mark = "+" if o is None else "~"
            lines.append(f"{mark} {r.id} [{r.surface}] ({', '.join(r.ac)}): {r.text}")
    return "\n".join(lines) or "(no change)"


def _renumber_new(tasks: list[PlanTask], old_max: int) -> list[PlanTask]:
    """Give tasks above old_max the ids old_max+1.. in stable topological order.

    A cycle among them leaves every id unchanged, so validate_plan reports it.
    """
    new = {t.id: t for t in tasks if t.id > old_max}
    order: list[int] = []
    remaining = set(new)
    while remaining:
        ready = [i for i in sorted(remaining)
                 if all(d not in remaining for d in new[i].depends_on)]
        if not ready:
            return tasks
        order.append(ready[0])
        remaining.discard(ready[0])
    mapping = {old: old_max + 1 + n for n, old in enumerate(order)}
    return [t.model_copy(update={"id": mapping.get(t.id, t.id),
                                 "depends_on": [mapping.get(d, d) for d in t.depends_on]})
            for t in tasks]


def replan(ctx: RunContext, old: Spec, new: Spec, plan: Plan, done_ids: set[int],
           greenfield: bool = False, repo_map: RepoMap | None = None) -> Plan:
    ctx.agent(AGENT, "working", "replanning")
    limits = ctx.cfg.factory.limits
    old_by_id = {t.id: t for t in plan.tasks}
    old_max = max(old_by_id, default=0)
    old_pending = {i for i in old_by_id if i not in done_ids}
    prompt = render("replan", spec_json=new.model_dump_json(), spec_diff=_spec_diff(old, new),
                    old_plan_json=plan.model_dump_json(), done_ids=sorted(done_ids),
                    repo_map=repo_map.render(8000) if repo_map else "",
                    min_tasks=limits.plan_min_tasks, max_tasks=limits.plan_max_tasks,
                    schema=json.dumps(Plan.model_json_schema()))

    def fixup(p: Plan) -> Plan:
        returned = [t for t in p.tasks if t.id not in done_ids]
        nxt = max([old_max, *(t.id for t in p.tasks)]) + 1
        remap: dict[int, int] = {}
        for t in returned:
            if t.id <= old_max and t.id not in old_pending:
                remap[t.id] = nxt
                nxt += 1
        kept = [t.model_copy(update={"id": remap.get(t.id, t.id),
                                     "depends_on": [remap.get(d, d) for d in t.depends_on]})
                for t in returned]
        kept = _renumber_new(kept, old_max)
        merged = [old_by_id[i] for i in sorted(done_ids) if i in old_by_id] + kept
        return Plan(version=plan.version + 1, tasks=sorted(merged, key=lambda t: t.id))

    new_plan = _ask_validated(ctx, [{"role": "user", "content": prompt}], new,
                              greenfield, done_ids, fixup, old_spec=old, prompt_name="replan",
                              repo_map=repo_map)
    new_plan.version = plan.version + 1

    present = {t.id for t in new_plan.tasks}
    acs, contract = changed_items(old, new)
    touched = set(acs) | set(contract)
    reopen = {t.id for t in new_plan.tasks if t.id in old_pending
              and (touched & {*t.acceptance, *t.contract_items} or t != old_by_id[t.id])}
    for i in old_pending - present:
        ctx.db.execute("UPDATE tasks SET status='skipped', blocked_reason='dropped by replan' "
                       "WHERE run_id=? AND id=?", (ctx.run_id, i))
    for t in new_plan.tasks:
        if t.id in done_ids:
            continue
        if t.id in old_pending:
            ctx.db.execute("UPDATE tasks SET title=?, kind=?, goal=?, spec_json=? "
                           "WHERE run_id=? AND id=?",
                           (t.title, t.kind, t.goal, t.model_dump_json(), ctx.run_id, t.id))
            # a task the new plan keeps runs again (a freeze or a missing dependency skipped
            # it); a blocked one too when the change request touches its ACs or contract items
            statuses = ("skipped", "blocked") if t.id in reopen else ("skipped",)
            marks = ",".join("?" for _ in statuses)
            ctx.db.execute("UPDATE tasks SET status='pending', blocked_reason=NULL "
                           f"WHERE run_id=? AND id=? AND status IN ({marks})",
                           (ctx.run_id, t.id, *statuses))
        else:
            _task_row(ctx, t)

    before = [t.title for t in plan.tasks]
    after = [t.title for t in new_plan.tasks]
    old_titles = {t.id: t.title for t in plan.tasks}
    added = [t.title for t in new_plan.tasks if t.id not in old_by_id]
    removed = [old_titles[i] for i in sorted(old_pending - present)]
    changed = [t.title for t in new_plan.tasks
               if t.id in old_pending and t != old_by_id[t.id]]
    diff = ["# Plan diff", ""]
    for head, items in (("Added", added), ("Removed", removed), ("Changed", changed)):
        diff += [f"## {head}", *([f"- {x}" for x in items] or ["- (none)"]), ""]
    ctx.write_artifact("plan.json", new_plan)
    ctx.write_artifact(f"plan_v{new_plan.version}.json", new_plan)
    ctx.write_artifact("plan_diff.md", "\n".join(diff))
    ctx.bus.emit(ctx.run_id, EventType.REPLAN, AGENT, f"plan updated to v{new_plan.version}",
                 before=before, after=after)
    ctx.agent(AGENT, "idle")
    return new_plan


CR_RECORD = "change_requests.json"


def cr_record(ctx: RunContext, cr_id: int, spec_version: int,
              plan_version: int | None) -> dict:
    """What one applied change request changed: the ACs it added or changed, the ACs it removed
    and its contract items (diff of spec v-1 and v), appended to change_requests.json for final
    QA. A request folded into the first spec (v1) has no earlier spec: every active AC."""
    def load(v: int) -> Spec | None:
        try:
            return Spec.model_validate_json(ctx.read_artifact(f"spec_v{v}.json"))
        except (FileNotFoundError, ValueError):
            return None

    new, old = load(spec_version), load(spec_version - 1) if spec_version > 1 else None
    if new is None:
        acs, removed, contract = [], [], []
    elif old is None:
        acs, removed, contract = [a.id for a in new.active_acs()], [], [c.id for c in new.contract]
    else:
        acs, contract = changed_items(old, new)
        removed = removed_acs(old, new)
    record = {"cr_id": cr_id, "spec_version": spec_version, "plan_version": plan_version,
              "acs": acs, "removed_acs": removed, "contract": contract,
              "initial_spec": spec_version <= 1}
    try:
        records = [r for r in json.loads(ctx.read_artifact(CR_RECORD)) if r.get("cr_id") != cr_id]
    except (FileNotFoundError, ValueError):
        records = []
    ctx.write_artifact(CR_RECORD, json.dumps([*records, record], indent=2))
    return record
