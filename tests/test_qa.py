import json
import sys
import threading

from autominds.artifacts import AcceptanceCriterion, Spec
from autominds.llm import LLMOutputError
from autominds.stations.qa import Acceptance, QAMapping, QARow, list_tests, run_final_qa
from autominds.workspace.detect import Commands

CMDS = Commands(stack="python", test=f"{sys.executable} -m pytest -q --junitxml=.autominds/junit.xml",
                test_report=".autominds/junit.xml")


def _spec():
    return Spec(summary="s", contract=[], acceptance=[
        AcceptanceCriterion(id="AC-1", text="adds"), AcceptanceCriterion(id="AC-2", text="subtracts"),
        AcceptanceCriterion(id="AC-3", text="gone", status="removed")])


def _mapping(*rows):
    return QAMapping(rows=[QARow(ac=a, covered_by=c) for a, c in rows])


def test_final_qa_marks_uncovered(ctx_factory):
    ctx = ctx_factory({"qa": [_mapping(("AC-1", ["tests/test_calc.py::test_add_ints"]))]},
                      repo="pyrepo")
    acc = run_final_qa(ctx, _spec(), CMDS, "main")
    assert acc.mapped
    assert [(r.ac, r.status) for r in acc.rows] == [("AC-1", "covered"), ("AC-2", "uncovered")]
    assert acc.rows[0].covered_by == ["tests/test_calc.py::test_add_ints"]
    assert acc.full_suite.passed == 2 and acc.full_suite.exit_code == 0
    run = ctx.db.one("SELECT * FROM test_runs WHERE run_id=? AND phase='final'", (ctx.run_id,))
    assert run["total"] == 2 and run["task_id"] is None
    assert json.loads(ctx.read_artifact("acceptance.json"))["rows"][1]["status"] == "uncovered"
    assert {r["status"] for r in ctx.db.query("SELECT status FROM agent_state")} == {"idle"}


def test_final_qa_drops_hallucinated_test_names(ctx_factory):
    ctx = ctx_factory({"qa": [_mapping(("AC-1", ["tests/test_calc.py::test_nope"]),
                                       ("AC-2", ["tests/test_calc.py::test_add_negative",
                                                 "tests/test_calc.py::test_fake"]))]},
                      repo="pyrepo")
    acc = run_final_qa(ctx, _spec(), CMDS, "main")
    assert [(r.ac, r.covered_by, r.status) for r in acc.rows] == [
        ("AC-1", [], "uncovered"), ("AC-2", ["tests/test_calc.py::test_add_negative"], "covered")]
    assert ctx.llm.calls[0]["prompt_name"] == "qa"
    prompt = ctx.llm.calls[0]["messages"][0]["content"]
    assert "tests/test_calc.py::test_add_ints" in prompt and "AC-3" not in prompt


def test_final_qa_llm_failure_is_unmapped(ctx_factory):
    ctx = ctx_factory({"qa": [LLMOutputError("bad json")]}, repo="pyrepo")
    acc = run_final_qa(ctx, _spec(), CMDS, "main")
    assert not acc.mapped and {r.status for r in acc.rows} == {"uncovered"}
    assert ctx.db.one("SELECT 1 AS x FROM events WHERE run_id=? AND type='error'", (ctx.run_id,))
    assert isinstance(Acceptance.model_validate_json(ctx.read_artifact("acceptance.json")), Acceptance)


def test_list_tests_still_reads_the_checkout_while_the_run_aborts(ctx_factory):
    """`git ls-files` is the factory's own read-only query: an abort never turns it into data."""
    ctx = ctx_factory(repo="pyrepo")
    ctx.shell.cancel = threading.Event()
    ctx.shell.cancel.set()
    assert "tests/test_calc.py::test_add_ints" in list_tests(ctx)
