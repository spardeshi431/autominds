import json
import sys

from autominds.artifacts import AcceptanceCriterion, Spec
from autominds.llm import LLMOutputError
from autominds.stations.qa import Acceptance, QAMapping, QARow, run_final_qa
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


# ---- verification per AC: a mapped test must have passed; generic per-AC verify kinds

from autominds.artifacts import Requirement  # noqa: E402
from autominds.stations.qa import ac_verify, outcome_of  # noqa: E402
from autominds.stations.qa import _row as qa_row  # noqa: E402
from autominds.workspace.testparse import TestResult  # noqa: E402


def _suite(failing=(), failed=None, parsed="pytest", code=None, total=5):
    failing = list(failing)
    failed = len(failing) if failed is None else failed
    return TestResult(passed=total - failed, failed=failed, errors=0, skipped=0, total=total,
                      failing=failing, parsed_from=parsed,
                      exit_code=(1 if failed else 0) if code is None else code)


def test_outcome_of_reads_the_failing_list():
    t = "tests/test_calc.py::test_add"
    assert outcome_of(t, _suite()) == "passed"
    assert outcome_of(t, _suite(["tests/test_calc.py::TestX::test_add[1]"])) == "failed"
    assert outcome_of(t, _suite(["tests.test_calc::test_add"], parsed="junit")) == "failed"
    assert outcome_of("pkg/a_test.go::TestAdd", _suite(["TestAdd/neg"], parsed="go")) == "failed"
    assert outcome_of("internal/app/a_test.go::TestAdd", _suite(
        ["example.com/m/internal/app [package failed]"], parsed="go")) == "failed"
    assert outcome_of(t, _suite(failed=1, parsed="jest")) == "unknown"  # unnamed failure
    assert outcome_of(t, _suite(parsed="exit_code", code=0)) == "passed"
    assert outcome_of(t, _suite(parsed="exit_code", code=2)) == "unknown"
    assert outcome_of(t, _suite(total=0)) == "unknown"


def test_rows_by_outcome_and_verify_kind(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    ac = AcceptanceCriterion(id="AC-1", text="README.md documents usage; GET /health is 200")
    t = ["tests/test_calc.py::test_add_ints"]
    assert qa_row(ctx, ac, t, _suite()).status == "covered"
    failing = qa_row(ctx, ac, t, _suite(["tests/test_calc.py::test_add_ints"]))
    assert failing.status == "failing" and "test_add_ints" in failing.note
    assert qa_row(ctx, ac, t, _suite(failed=1, parsed="vitest")).status == "unverified"
    assert qa_row(ctx, ac, [], _suite()).status == "uncovered"
    assert qa_row(ctx, ac, [], _suite(), "file_check").status == "covered"
    gone = AcceptanceCriterion(id="AC-2", text="docs/missing.md exists")
    assert qa_row(ctx, gone, [], _suite(), "file_check").status == "uncovered"
    assert qa_row(ctx, ac, t, _suite(), "manual").status == "unverified"
    probe = qa_row(ctx, ac, [], _suite(), "http_probe")
    assert (probe.status, probe.verify, probe.note) == ("unverified", "http_probe",
                                                        "left to the smoke run")
    assert qa_row(ctx, ac, t, _suite(), "http_probe").status == "covered"  # a passing test


def test_ac_verify_from_the_requirements():
    spec = Spec(summary="s", contract=[], acceptance=[
        AcceptanceCriterion(id="AC-1", text="a"), AcceptanceCriterion(id="AC-2", text="b"),
        AcceptanceCriterion(id="AC-3", text="c")], requirements=[
        Requirement(id="R-1", text="x", ac=["AC-1", "AC-2"], verify="http_probe"),
        Requirement(id="R-2", text="y", ac=["AC-2"], verify="unit_test")])
    by_id = {a.id: a for a in spec.acceptance}
    assert [ac_verify(spec, by_id[i]) for i in ("AC-1", "AC-2", "AC-3")] == [
        "http_probe", "test", ""]


def test_final_qa_sends_problem_and_snippets_and_records_gaps(ctx_factory):
    mapping = QAMapping(rows=[QARow(ac="AC-1", covered_by=["tests/test_calc.py::test_add_ints"])],
                        gaps=["a responsive web dashboard", " "])
    ctx = ctx_factory({"qa": [mapping]}, repo="pyrepo")
    ctx.db.update("runs", {"id": ctx.run_id}, problem="Build a responsive web dashboard")
    acc = run_final_qa(ctx, _spec(), CMDS, "main")
    prompt = ctx.llm.calls[0]["messages"][0]["content"]
    assert "Build a responsive web dashboard" in prompt and "gaps" in prompt
    assert "### tests/test_calc.py::test_add_ints" in prompt and "def test_add_ints" in prompt
    assert acc.gaps == ["a responsive web dashboard"]
    ev = ctx.db.one("SELECT summary, payload_json FROM events WHERE type='qa.result'")
    payload = json.loads(ev["payload_json"])
    assert ev["summary"] == "final QA: 1/2 acceptance criteria verified, 1 gap(s)"
    assert [(r["ac"], r["status"]) for r in payload["rows"]] == [("AC-1", "covered"),
                                                                ("AC-2", "uncovered")]
    assert payload["gaps"] == ["a responsive web dashboard"] and payload["mapped"] is True
    assert payload["suite"]["exit_code"] == 0 and payload["rows"][0]["text"] == "adds"
