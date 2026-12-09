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
    ("missing_file", "does not exist"), ("uncovered_ac", "AC-2"),
    ("unassigned_contract", "C-1"), ("forward_dep", "depends on"),
    ("greenfield_no_scaffold", "scaffold")])
def test_validate_plan_errors(mutation, needle, tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc/ops.py").write_text("x")
    greenfield = False
    p = good_plan().model_dump()
    if mutation == "missing_file":
        p["tasks"][0]["files"] = ["nope.py"]
    elif mutation == "uncovered_ac":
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
    bad = plan_of(task(1, acceptance=["AC-1"], contract_items=["C-1"], files=["ghost.py"]),
                  task(2, acceptance=["AC-2"], depends_on=[1]))
    ctx, rmap = _planner_ctx(ctx_factory, [bad, good_plan()])
    plan = run_planner(ctx, SPEC, "ctx", rmap, False)
    rows = ctx.db.query("SELECT * FROM tasks WHERE run_id='run-test'")
    assert len(rows) == len(plan.tasks) == 2
    assert all(r["status"] == "pending" for r in rows)
    second = ctx.llm.calls[1]["messages"]
    assert "ghost.py does not exist" in second[-1]["content"]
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
