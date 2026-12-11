import pytest

from autominds.artifacts import Plan, Spec
from autominds.config import Limits
from autominds.stations.planner import PlanInvalid, replan, run_planner, validate_plan
from autominds.workspace.repomap import build_repo_map

SPEC = Spec.model_validate(dict(
    summary="s",
    acceptance=[dict(id="AC-1", text="a"), dict(id="AC-2", text="b")],
    contract=[dict(id="C-1", kind="symbol", value="calc.ops.add", ac=["AC-1"])]))


def task(i, **kw):
    d = dict(id=i, title=f"t{i}", kind="feature", goal="g", acceptance=[], contract_items=[],
             files=["calc/ops.py"], tests_to_add=["test"], depends_on=[])
    d.update(kw)
    return d


def plan_of(*tasks, version=1):
    return Plan.model_validate(dict(version=version, tasks=list(tasks)))


def good_plan():
    return plan_of(task(1, acceptance=["AC-1"], contract_items=["C-1"]),
                   task(2, acceptance=["AC-2"], depends_on=[1]))


@pytest.mark.parametrize("mutation,needle", [
    ("uncovered_ac", "AC-2"),
    ("unassigned_contract", "C-1"), ("forward_dep", "depends on"),
    ("greenfield_no_scaffold", "scaffold")])
def test_validate_plan_errors(mutation, needle, tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc/ops.py").write_text("x")
    greenfield = False
    p = good_plan().model_dump()
    if mutation == "uncovered_ac":
        p["tasks"][1]["acceptance"] = []
    elif mutation == "unassigned_contract":
        p["tasks"][0]["contract_items"] = []
    elif mutation == "forward_dep":
        p["tasks"][0]["depends_on"] = [2]
    else:
        greenfield = True
    errors = validate_plan(Plan.model_validate(p), SPEC, tmp_path, Limits(), greenfield)
    assert any(needle in e for e in errors), errors


def test_validate_plan_ok_and_edge_cases(tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc/ops.py").write_text("x")
    lim = Limits()
    assert validate_plan(good_plan(), SPEC, tmp_path, lim, False) == []
    p = good_plan().model_dump()
    p["tasks"][0]["files"] = ["./calc/ops.py"]
    assert validate_plan(Plan.model_validate(p), SPEC, tmp_path, lim, False) == []
    p["tasks"][0]["files"] = ["new.py"]
    p["tasks"][0]["kind"] = "scaffold"
    assert validate_plan(Plan.model_validate(p), SPEC, tmp_path, lim, True) == []
    p["tasks"][1]["id"] = 1
    assert any("unique" in e for e in validate_plan(Plan.model_validate(p), SPEC, tmp_path, lim, True))
    assert validate_plan(good_plan(), SPEC, tmp_path, Limits(plan_max_tasks=1), False)
    removed = SPEC.model_copy(deep=True)
    removed.acceptance[1].status = "removed"
    p2 = plan_of(task(1, acceptance=["AC-1"], contract_items=["C-1"]))
    assert validate_plan(p2, removed, tmp_path, lim, False) == []


def _planner_ctx(ctx_factory, script):
    ctx = ctx_factory({"planner": script}, repo="pyrepo")
    return ctx, build_repo_map(ctx.workdir)


def test_planner_retries_with_errors_then_succeeds(ctx_factory):
    bad = plan_of(task(1, acceptance=["AC-1"], contract_items=["C-1"]),
                  task(2, acceptance=["AC-2"], depends_on=[3]))
    ctx, rmap = _planner_ctx(ctx_factory, [bad, good_plan()])
    plan = run_planner(ctx, SPEC, "ctx", rmap, False)
    rows = ctx.db.query("SELECT * FROM tasks WHERE run_id='run-test'")
    assert len(rows) == len(plan.tasks) == 2
    assert all(r["status"] == "pending" for r in rows)
    second = ctx.llm.calls[1]["messages"]
    assert "depends on unknown task 3" in second[-1]["content"]
    assert [c["prompt_name"] for c in ctx.llm.calls] == ["planner", "planner"]
    assert second[-2]["role"] == "assistant"
    assert "plan.md" in {p.name for p in ctx.art_dir.iterdir()}
    assert (ctx.art_dir / "plan.json").exists()


def test_planner_gives_up_after_two_reasks(ctx_factory):
    bad = plan_of(task(1, files=["ghost.py"]))
    ctx, rmap = _planner_ctx(ctx_factory, [bad, bad, bad])
    with pytest.raises(PlanInvalid) as e:
        run_planner(ctx, SPEC, "ctx", rmap, False)
    assert e.value.errors
    assert len(ctx.llm.calls) == 3
    assert ctx.db.query("SELECT 1 FROM tasks WHERE run_id='run-test'") == []


def _seed(ctx_factory, script, ids=(1, 2, 3)):
    ctx, rmap = _planner_ctx(ctx_factory, [])
    mk = {1: task(1, acceptance=["AC-1"], contract_items=["C-1"]),
          2: task(2, acceptance=["AC-2"], depends_on=[1]),
          3: task(3, title="pending3", depends_on=[2]),
          4: task(4, title="pending4", depends_on=[2])}
    old = plan_of(*[mk[i] for i in ids])
    for t in old.tasks:
        ctx.db.insert("tasks", run_id="run-test", id=t.id, title=t.title, kind=t.kind,
                      goal=t.goal, spec_json=t.model_dump_json(), status="pending")
    ctx.llm.script["planner"] = script
    return ctx, rmap, old


def test_replan_keeps_done_tasks_and_appends(ctx_factory):
    # old ids 1,2,4 (3 unused); LLM rewrites done tasks, updates pending 4, and
    # adds a new task with the unused/stale id 3 which must be renumbered to 5.
    returned = plan_of(
        task(1, title="REWRITTEN", acceptance=["AC-1"], contract_items=["C-1"]),
        task(2, title="REWRITTEN2", acceptance=["AC-2"]),
        task(3, title="brand new", depends_on=[1]),
        task(4, title="pending4 updated", depends_on=[2]))
    ctx, rmap, old = _seed(ctx_factory, [returned], ids=(1, 2, 4))
    out = replan(ctx, SPEC, SPEC.model_copy(deep=True), old, {1, 2}, repo_map=rmap)
    by_id = {t.id: t for t in out.tasks}
    assert by_id[1] == old.tasks[0] and by_id[2] == old.tasks[1]
    assert by_id[5].title == "brand new" and by_id[5].depends_on == [1]
    assert by_id[4].title == "pending4 updated" and by_id[4].depends_on == [2]
    assert out.version == 2
    assert {"plan_v2.json", "plan_diff.md", "plan.json"} <= {p.name for p in ctx.art_dir.iterdir()}
    diff = ctx.read_artifact("plan_diff.md")
    assert "brand new" in diff and "pending4 updated" in diff
    ev = ctx.db.one("SELECT payload_json FROM events WHERE type='replan'")
    assert ev is not None and "brand new" in ev["payload_json"]
    assert ctx.db.one("SELECT status FROM tasks WHERE run_id='run-test' AND id=5")["status"] == "pending"
    assert ctx.db.one("SELECT title FROM tasks WHERE run_id='run-test' AND id=4")["title"] == "pending4 updated"


def test_replan_dropped_pending_task_is_skipped(ctx_factory):
    returned = plan_of(task(1, acceptance=["AC-1"], contract_items=["C-1"]),
                       task(2, acceptance=["AC-2"], depends_on=[1]))
    ctx, rmap, old = _seed(ctx_factory, [returned])
    out = replan(ctx, SPEC, SPEC, old, {1, 2}, repo_map=rmap)
    assert [t.id for t in out.tasks] == [1, 2]
    row = ctx.db.one("SELECT status, blocked_reason FROM tasks WHERE run_id='run-test' AND id=3")
    assert row["status"] == "skipped" and row["blocked_reason"] == "dropped by replan"
    assert "pending3" in ctx.read_artifact("plan_diff.md")


def _replan_with(ctx_factory, returned_tasks, ids=(1, 2, 4)):
    ctx, rmap, old = _seed(ctx_factory, [plan_of(*returned_tasks)], ids=ids)
    return replan(ctx, SPEC, SPEC.model_copy(deep=True), old, {1, 2}, repo_map=rmap)


def _base():
    return [task(1, acceptance=["AC-1"], contract_items=["C-1"]),
            task(2, acceptance=["AC-2"], depends_on=[1])]


def test_replan_two_stale_ids(ctx_factory):
    # old ids 1,2,5 (done 1,2; pending 5); stale ids 3 and 4
    ctx, rmap = _planner_ctx(ctx_factory, [])
    mk = plan_of(*_base(), task(5, title="p5", depends_on=[2]))
    for t in mk.tasks:
        ctx.db.insert("tasks", run_id="run-test", id=t.id, title=t.title, kind=t.kind,
                      goal=t.goal, spec_json=t.model_dump_json(), status="pending")
    ctx.llm.script["planner"] = [plan_of(*_base(), task(3, title="s3"), task(4, title="s4"),
                                         task(5, title="p5", depends_on=[2]))]
    out = replan(ctx, SPEC, SPEC, mk, {1, 2}, repo_map=rmap)
    ids = {t.title: t.id for t in out.tasks}
    assert ids["s3"] == 6 and ids["s4"] == 7 and ids["p5"] == 5
    assert len({t.id for t in out.tasks}) == len(out.tasks)


def test_replan_stale_collides_with_new_id(ctx_factory):
    out = _replan_with(ctx_factory, [*_base(), task(3, title="stale"),
                                     task(4, title="p4"), task(5, title="new")])
    ids = {t.title: t.id for t in out.tasks}
    assert ids == {"t1": 1, "t2": 2, "p4": 4, "new": 5, "stale": 6}
    assert len({t.id for t in out.tasks}) == len(out.tasks)


def test_replan_dependency_on_stale_is_remapped(ctx_factory):
    # stale 3 and new 7 (depends on 3) are renumbered topologically: stale first.
    out = _replan_with(ctx_factory, [*_base(), task(3, title="stale"), task(4, title="p4"),
                                     task(7, title="new", depends_on=[3])])
    t = {x.title: x for x in out.tasks}
    assert t["stale"].id < t["new"].id and t["new"].depends_on == [t["stale"].id]
    assert [x.id for x in out.tasks] == [1, 2, 4, 5, 6]


def test_replan_reversed_new_task_ids_swap(ctx_factory):
    out = _replan_with(ctx_factory, [*_base(), task(4, title="p4"),
                                     task(5, title="a", depends_on=[6]),
                                     task(6, title="b", depends_on=[2])])
    t = {x.title: x for x in out.tasks}
    assert t["b"].id == 5 and t["a"].id == 6 and t["a"].depends_on == [5]


def test_replan_empty_plan_reasked(ctx_factory):
    # nothing done, so an empty reply reaches validate_plan's min-tasks error
    ctx, rmap, old = _seed(ctx_factory, [], ids=(1, 2, 4))
    ctx.llm.script["planner"] = [plan_of(), plan_of(*_base(), task(4, title="p4"))]
    out = replan(ctx, SPEC, SPEC.model_copy(deep=True), old, set(), repo_map=rmap)
    assert [t.id for t in out.tasks] == [1, 2, 4]
    assert len(ctx.llm.calls) == 2
    assert [c["prompt_name"] for c in ctx.llm.calls] == ["replan", "replan"]
    assert "must be between" in ctx.llm.calls[1]["messages"][-1]["content"]


def test_validate_unknown_references(tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc/ops.py").write_text("x")
    lim = Limits()
    for field, val, needle in (("depends_on", [9], "depends on unknown task 9"),
                               ("acceptance", ["AC-1", "AC-2", "AC-9"], "unknown AC-9"),
                               ("contract_items", ["C-1", "C-9"], "unknown C-9")):
        p = good_plan().model_dump()
        p["tasks"][1][field] = val
        errs = validate_plan(Plan.model_validate(p), SPEC, tmp_path, lim, False)
        assert any(needle in e for e in errs), (needle, errs)


def test_validate_removed_ac_reference_ok(tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc/ops.py").write_text("x")
    spec = SPEC.model_copy(deep=True)
    spec.acceptance[1].status = "removed"
    p = plan_of(task(1, acceptance=["AC-1", "AC-2"], contract_items=["C-1"]))
    assert validate_plan(p, spec, tmp_path, Limits(), False) == []


# ---------------------------------------------------------------- replan validation (A2-C4, A2-C3)

def _seed_done(ctx, n, status="merged"):
    old = plan_of(*[task(i, acceptance=["AC-1"] if i == 1 else ["AC-2"],
                         contract_items=["C-1"] if i == 1 else []) for i in range(1, n + 1)])
    for t in old.tasks:
        ctx.db.insert("tasks", run_id="run-test", id=t.id, title=t.title, kind=t.kind,
                      goal=t.goal, spec_json=t.model_dump_json(), status=status)
    return old


def test_replan_counts_only_remaining_tasks_against_the_cap(ctx_factory):
    ctx, rmap = _planner_ctx(ctx_factory, [])
    old = _seed_done(ctx, 8)  # a plan at the cap, all of it done
    new = SPEC.model_copy(deep=True)
    new.version = 2
    new.acceptance.append(SPEC.acceptance[0].model_copy(update={"id": "AC-3", "text": "c",
                                                                 "status": "added"}))
    ctx.llm.script["planner"] = [plan_of(*[t.model_dump() for t in old.tasks],
                                         task(9, acceptance=["AC-3"]))]
    out = replan(ctx, SPEC, new, old, set(range(1, 9)), repo_map=rmap)
    assert [t.id for t in out.tasks] == list(range(1, 10))
    assert len(ctx.llm.calls) == 1  # valid at once: 1 remaining task, not 9


def test_replan_change_to_done_task_needs_a_follow_up(ctx_factory):
    ctx, rmap = _planner_ctx(ctx_factory, [])
    old = _seed_done(ctx, 2)
    new = SPEC.model_copy(deep=True)
    new.version = 2
    new.acceptance[0] = new.acceptance[0].model_copy(update={"text": "a, case-insensitive",
                                                             "status": "changed"})
    new.contract[0] = new.contract[0].model_copy(update={"value": "calc.ops.add_ci"})
    same = plan_of(*[t.model_dump() for t in old.tasks])  # no follow-up: invalid
    follow = plan_of(*[t.model_dump() for t in old.tasks],
                     task(3, title="follow-up", acceptance=["AC-1"], contract_items=["C-1"]))
    ctx.llm.script["planner"] = [same, follow]
    out = replan(ctx, SPEC, new, old, {1, 2}, repo_map=rmap)
    assert [t.title for t in out.tasks][-1] == "follow-up"
    reask = ctx.llm.calls[1]["messages"][-1]["content"]
    assert "AC-1" in reask and "C-1" in reask and "follow-up" in reask


def test_replan_without_changes_may_add_nothing(ctx_factory):
    ctx, rmap = _planner_ctx(ctx_factory, [])
    old = _seed_done(ctx, 2)
    ctx.llm.script["planner"] = [plan_of(*[t.model_dump() for t in old.tasks])]
    out = replan(ctx, SPEC, SPEC.model_copy(deep=True), old, {1, 2}, repo_map=rmap)
    assert [t.id for t in out.tasks] == [1, 2]


def test_replan_keeping_a_skipped_task_makes_it_pending(ctx_factory):
    ctx, rmap, old = _seed(ctx_factory, [], ids=(1, 2, 3))
    ctx.db.execute("UPDATE tasks SET status='merged' WHERE id IN (1, 2)")
    ctx.db.execute("UPDATE tasks SET status='skipped', blocked_reason='freeze' WHERE id=3")
    ctx.llm.script["planner"] = [plan_of(*_base(), task(3, title="pending3 again", depends_on=[2]))]
    replan(ctx, SPEC, SPEC.model_copy(deep=True), old, {1, 2}, repo_map=rmap)
    row = ctx.db.one("SELECT status, blocked_reason FROM tasks WHERE run_id='run-test' AND id=3")
    assert (row["status"], row["blocked_reason"]) == ("pending", None)


def test_analyst_writes_spec_v1(ctx_factory):
    from autominds.stations.analyst import _write
    ctx = ctx_factory()
    _write(ctx, SPEC)
    assert Spec.model_validate_json(ctx.read_artifact("spec_v1.json")) == SPEC


def test_validate_plan_moves_missing_files_to_new_files(tmp_path):
    """A2-I4 (changes the earlier "does not exist" error): a path the planner expects to touch
    but that is not there yet is a new file, not a reason to fail the run."""
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc/ops.py").write_text("x")
    p = good_plan()
    p.tasks[0].files = ["calc/ops.py", "./calc/new.py"]
    assert validate_plan(p, SPEC, tmp_path, Limits(), False) == []
    assert p.tasks[0].files == ["calc/ops.py"] and p.tasks[0].new_files == ["calc/new.py"]


@pytest.mark.parametrize("name, kw", [
    ("planner", dict(min_tasks=1, max_tasks=8, greenfield=False, schema="{}", spec_json="{}",
                     context_md="c", repo_map="m")),
    ("replan", dict(max_tasks=8, schema="{}", spec_json="{}", spec_diff="d", old_plan_json="{}",
                    done_ids="[]", repo_map="m")),
])
def test_planner_prompts_ask_for_vertical_single_owner_tasks(name, kw):
    from autominds.prompts import render
    text = render(name, **kw)
    assert "vertical slice" in text and "exactly one task" in text
