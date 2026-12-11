"""Review threads: review comments become threads the developer answers and the reviewer decides."""
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.artifacts import (
    AcceptanceCriterion,
    ContractItem,
    DeveloperReplies,
    DeveloperReply,
    PlanTask,
    Review,
    ReviewItem,
    Spec,
    ThreadDecision,
)
from autominds.config import load_config
from autominds.db import now_iso
from autominds.hands.brief import TaskBrief
from autominds.llm import LLM
from autominds.review_threads import MAX_NEW_ITEMS, ThreadStore, brief_line, verdict
from autominds.stations.developer_reply import run_developer_reply
from autominds.stations.gate import GateResult
from autominds.stations.reviewer import DIFF_LIMIT, run_reviewer
from autominds.stations.standards import SkillDoc
from autominds.workspace.testdiff import TestChanges
from tests.conftest import REPO_ROOT
from tests.orch_helpers import APPROVE, GOOD_ADD, MUL, _events, _plan, _task, _tasks  # noqa: F401

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "review_off"
TWO_MUSTS = Review(verdict="changes_requested", summary="no", items=[
    ReviewItem(severity="must", file="calc/mul.py", text="rename mul to multiply"),
    ReviewItem(severity="must", text="add a docstring")])
TWO_MUSTS_LINED = Review(verdict="changes_requested", summary="no", items=[
    ReviewItem(severity="must", file="calc/mul.py", line=1, text="rename mul to multiply"),
    ReviewItem(severity="must", text="add a docstring")])


def _golden(name: str) -> str:
    return (GOLDEN / name).read_text(encoding="utf-8")


def _gate(modified=(), lint_ok=True):
    return GateResult(passed=True, reasons=[], tests=None, new_failures=[], tests_added=1,
                      test_changes=TestChanges(deleted=[], removed_defs={}, skipped_added=[],
                                               modified_existing=list(modified)),
                      contract_missing=[], diff_lines=1, secrets=[], lint_ok=lint_ok,
                      build_ok=None, lint_output="E501 too long")


def _utask():
    return PlanTask(id=1, title="t", kind="feature", goal="g", acceptance=["AC-1"],
                    contract_items=["C-1"], files=[], tests_to_add=[])


def _uspec():
    return Spec(summary="s", acceptance=[AcceptanceCriterion(id="AC-1", text="adds"),
                                         AcceptanceCriterion(id="AC-2", text="gone", status="removed")],
                contract=[ContractItem(id="C-1", kind="symbol", value="divide")])


def _rows(db, table):
    return db.query(f"SELECT * FROM {table}")


# ------------------------------------------------------------------ ThreadStore

def test_add_items_caps_and_orders(db):
    store = ThreadStore(db, "r1")
    items = []
    for n in range(15):  # 5 should, 10 must, interleaved
        sev = "should" if n % 3 == 0 else "must"
        items.append(ReviewItem(severity=sev, file=f"f{n}.py", line=n + 1, text=f"item {n}"))
    made = store.add_items(1, 0, 1, items)
    assert MAX_NEW_ITEMS == 12 and len(made) == 12
    assert [t.severity for t in made] == ["must"] * 10 + ["should"] * 2
    assert [t.text for t in made[:10]] == [i.text for i in items if i.severity == "must"]
    assert [t.text for t in made[10:]] == ["item 0", "item 3"]
    assert all(t.status == "open" and t.attempt == 0 and t.opened_round == 1 and t.task_id == 1
               and t.replies == [] for t in made)
    assert made[0].file == "f1.py" and made[0].line == 2
    assert [t.id for t in store.open_threads(1, 0)] == [t.id for t in made]
    assert store.open_threads(1, 1) == [] and store.open_threads(2, 0) == []
    assert len(_rows(db, "review_threads")) == 12


def test_add_items_puts_test_mod_first_and_skips_open_duplicates(db):
    store = ThreadStore(db, "r1")
    reviewer = [ReviewItem(severity="must", text=f"m{n}") for n in range(12)]
    test_mod = ReviewItem(severity="must", file="tests/t.py", text="test file tests/t.py was "
                          "modified without an approved AC citation", test_mod=True)
    made = store.add_items(1, 0, 1, [*reviewer, test_mod])
    assert len(made) == 12 and made[0].text == test_mod.text  # the code-enforced rule is kept
    again = store.add_items(1, 0, 2, [test_mod, ReviewItem(severity="should", text="new")])
    assert [t.text for t in again] == ["new"]  # the still-open test-mod thread is not repeated


def test_apply_decisions(db):
    store = ThreadStore(db, "r1")
    a, b, c, d = store.add_items(1, 0, 1, [ReviewItem(severity="must", text=x) for x in "abcd"])
    (other,) = store.add_items(1, 1, 1, [ReviewItem(severity="must", text="other attempt")])
    store.add_reply(a.id, "developer", 2, "renamed", "fixed")
    store.add_reply(b.id, "developer", 2, "out of scope", "wont_fix")
    store.add_reply(c.id, "developer", 2, "later", "not_addressed")
    changed = store.apply_decisions(1, 0, 2, [
        ThreadDecision(thread_id=a.id, resolved=True),
        ThreadDecision(thread_id=b.id, resolved=True, note="agreed"),
        ThreadDecision(thread_id=c.id, resolved=False, note="tests still call mul"),
        ThreadDecision(thread_id=9999, resolved=True),
        ThreadDecision(thread_id=other.id, resolved=True),
    ])
    assert {t.id: t.status for t in changed} == {a.id: "resolved", b.id: "wont_fix",
                                                 c.id: "open"}
    by_id = {t.id: t for t in store.threads(1)}
    assert by_id[a.id].status == "resolved" and by_id[b.id].status == "wont_fix"
    assert by_id[c.id].status == "open" and by_id[d.id].status == "open"  # no decision: open
    assert by_id[other.id].status == "open"  # another attempt's thread is never touched
    last = by_id[c.id].replies[-1]
    assert (last.author, last.round, last.text, last.status) == (
        "reviewer", 2, "tests still call mul", None)
    assert [r.author for r in by_id[c.id].replies] == ["developer", "reviewer"]
    assert [t.id for t in store.open_threads(1, 0)] == [c.id, d.id]


def test_verdict_open_must(db):
    store = ThreadStore(db, "r1")
    must, _should = store.add_items(1, 0, 1, [ReviewItem(severity="must", text="m"),
                                             ReviewItem(severity="should", text="s")])
    assert verdict([]) == "approve"
    assert verdict(store.open_threads(1, 0)) == "changes_requested"
    store.apply_decisions(1, 0, 2, [ThreadDecision(thread_id=must.id, resolved=True)])
    assert verdict(store.open_threads(1, 0)) == "approve"  # an open `should` never blocks
    assert verdict(store.threads(1)) == "approve"  # resolved musts do not count


def test_github_ids_and_brief_line(db):
    store = ThreadStore(db, "r1")
    t, u = store.add_items(1, 0, 1, [
        ReviewItem(severity="must", file="calc/mul.py", line=4, text="rename"),
        ReviewItem(severity="should", text="docstring")])
    reply = store.add_reply(t.id, "developer", 2, "done", "fixed")
    store.set_github(t.id, comment_id=11, thread_node_id="PRRT_1", url="https://gh/c/11")
    store.set_github(t.id, url="https://gh/c/11b")  # only the given fields change
    store.set_reply_github(reply.id, comment_id=12, url="https://gh/c/12")
    got = store.threads(1)[0]
    assert (got.gh_comment_id, got.gh_thread_id, got.gh_url) == (11, "PRRT_1", "https://gh/c/11b")
    assert got.replies[0].gh_url == "https://gh/c/12"
    assert brief_line(t) == f"[#{t.id}] (must) calc/mul.py:4 — rename"
    assert brief_line(u) == f"[#{u.id}] (should) — docstring"


# ------------------------------------------------------------------ developer replies

class _Gateway:
    """A gateway whose every model answers with the same reply."""

    def __init__(self, bus, content):
        self.bus, self.content, self.calls = bus, content, 0

    def chat(self, run_id, agent, task_id, body, **extra):
        self.calls += 1
        return {"choices": [{"message": {"content": self.content}}]}


def test_developer_reply_drops_unknown_and_survives_bad_output(ctx_factory):
    ctx = ctx_factory()
    store = ThreadStore(ctx.db, ctx.run_id)
    t1, t2 = store.add_items(1, 0, 1, [ReviewItem(severity="must", text="rename mul"),
                                       ReviewItem(severity="should", text="docstring")])
    ctx.llm.script["developer"] = [DeveloperReplies(replies=[
        DeveloperReply(thread_id=t1.id, status="fixed", reply="renamed in calc/mul.py"),
        DeveloperReply(thread_id=4242, status="fixed", reply="unknown thread"),
        DeveloperReply(thread_id=t2.id, status="wont_fix", reply="out of scope")])]
    out = run_developer_reply(ctx, _utask(), store.open_threads(1, 0), "d" * 40_000, _gate(),
                              "qwen3-coder", 2)
    assert [(r.thread_id, r.status) for r in out] == [(t1.id, "fixed"), (t2.id, "wont_fix")]
    call = ctx.llm.calls[0]
    assert (call["agent"], call["prompt_name"], call["task_id"], call["model_key"]) == (
        "developer", "developer_reply", 1, "qwen3-coder")
    prompt = call["messages"][0]["content"]
    assert f"#{t1.id}" in prompt and "rename mul" in prompt and "docstring" in prompt
    assert "…[diff truncated]" in prompt and "d" * (DIFF_LIMIT + 1) not in prompt

    # a model that never returns the right shape: no replies, an error event, never a raise
    ladder = ctx.cfg.models.ladder("developer")
    gw = _Gateway(ctx.bus, '{"replies": "all fixed"}')
    ctx.llm = LLM(gw, ctx.run_id, ctx.cfg.models)
    assert run_developer_reply(ctx, _utask(), store.open_threads(1, 0), "+x\n", _gate(),
                               ladder[0], 2) == []
    assert gw.calls >= 2
    errors = [e for e in ctx.db.query("SELECT * FROM events WHERE type='error'")
              if e["actor"] == "developer"]
    assert len(errors) == 1 and "developer replies unavailable" in errors[0]["summary"]
    assert all(t.replies == [] for t in store.open_threads(1, 0))


def test_reply_length_capped(ctx_factory):
    assert len(DeveloperReply(thread_id=1, status="fixed", reply="x" * 700).reply) == 600
    assert DeveloperReply.model_json_schema()["properties"]["reply"]["maxLength"] == 600
    ctx = ctx_factory()
    store = ThreadStore(ctx.db, ctx.run_id)
    (t,) = store.add_items(1, 0, 1, [ReviewItem(severity="must", text="rename mul")])
    ctx.llm.script["developer"] = [json.dumps({"replies": [
        {"thread_id": f"#{t.id}", "status": "won't fix", "reply": "y" * 900}]})]
    (r,) = run_developer_reply(ctx, _utask(), [t], "+x\n", _gate(), "qwen3-coder", 2)
    assert r.thread_id == t.id and r.status == "wont_fix" and r.reply == "y" * 600


def test_review_parsing_is_lenient():
    review = Review.model_validate({
        "verdict": "approve",
        "items": [{"severity": "must", "file": "a.py", "line": 0, "text": "x"},
                  {"severity": "must", "file": "a.py", "line": "12", "text": "y"},
                  {"severity": "should", "file": "a.py", "line": "10-12", "text": "z"}],
        "thread_decisions": [{"thread_id": "#3", "resolved": True},
                             {"thread_id": "three", "resolved": True},
                             {"thread_id": 4, "resolved": False, "note": None}]})
    assert [i.line for i in review.items] == [None, 12, None]
    assert [(d.thread_id, d.resolved, d.note) for d in review.thread_decisions] == [
        (3, True, ""), (4, False, "")]


# ------------------------------------------------------------------ orchestrator

def _threads_on(env):
    env.cfg.factory.review_threads = True


def _reviewer_prompts(env):
    return [c["messages"][0]["content"] for c in env.llm.calls if c["agent"] == "reviewer"]


def test_conversation_round_trip(orch_env):
    env = orch_env
    _threads_on(env)
    env.llm.script["developer"] = [DeveloperReplies(replies=[
        DeveloperReply(thread_id=1, status="fixed", reply="renamed to multiply"),
        DeveloperReply(thread_id=2, status="fixed", reply="docstring added")])]
    resolve_both = Review(verdict="approve", summary="ok", thread_decisions=[
        ThreadDecision(thread_id=1, resolved=True), ThreadDecision(thread_id=2, resolved=True)])
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL, (1, 1): MUL},
                          reviews=[TWO_MUSTS_LINED, resolve_both])
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["review_rounds"] == 1 and t["attempts"] == 0
    assert [e["payload"]["verdict"] for e in _events(env, rid, "review.verdict")] == [
        "changes_requested", "approve"]
    threads = ThreadStore(env.db, rid).threads(1)
    assert [(x.id, x.status, x.opened_round, x.attempt) for x in threads] == [
        (1, "resolved", 1, 0), (2, "resolved", 1, 0)]
    assert [[(r.author, r.round, r.status, r.text) for r in x.replies] for x in threads] == [
        [("developer", 2, "fixed", "renamed to multiply")],
        [("developer", 2, "fixed", "docstring added")]]
    assert [c["brief"].review_items for c in env.hands.calls] == [
        [], ["[#1] (must) calc/mul.py:1 — rename mul to multiply", "[#2] (must) — add a docstring"]]
    dev = [c for c in env.llm.calls if c["agent"] == "developer"]
    assert len(dev) == 1 and dev[0]["prompt_name"] == "developer_reply"
    assert not [d for d in _events(env, rid, "decision")
                if d["summary"] == "merged with open review items"]
    art = env.cfg.factory.runs_dir / rid / "artifacts"
    review2 = json.loads((art / "review_1_2.json").read_text())
    assert review2["verdict"] == "approve"
    assert review2["thread_decisions"] == [{"thread_id": 1, "resolved": True, "note": ""},
                                           {"thread_id": 2, "resolved": True, "note": ""}]


def test_reviewer_sees_open_threads_and_replies(orch_env):
    env = orch_env
    _threads_on(env)
    env.llm.script["developer"] = [
        DeveloperReplies(replies=[
            DeveloperReply(thread_id=1, status="fixed", reply="renamed to multiply"),
            DeveloperReply(thread_id=2, status="not_addressed", reply="next round")]),
        DeveloperReplies(replies=[
            DeveloperReply(thread_id=2, status="fixed", reply="docstring added now")])]
    keep_2 = Review(verdict="approve", summary="", thread_decisions=[
        ThreadDecision(thread_id=1, resolved=True),
        ThreadDecision(thread_id=2, resolved=False, note="mul still has no docstring")])
    resolve_2 = Review(verdict="approve", summary="",
                       thread_decisions=[ThreadDecision(thread_id=2, resolved=True)])
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL, (1, 1): MUL, (1, 2): MUL},
                          reviews=[TWO_MUSTS_LINED, keep_2, resolve_2])
    assert status == "done" and _tasks(env, rid)[1]["status"] == "merged"
    first, second, third = _reviewer_prompts(env)
    for p in (first, second, third):  # the thread rules are in every review of a threads run
        assert "thread_decisions" in p and "at most 12" in p and "line number" in p
    assert "## Open review threads" not in first
    assert "#1 (must) calc/mul.py:1: rename mul to multiply" in second
    assert "#2 (must): add a docstring" in second
    assert "developer, round 2 (fixed): renamed to multiply" in second
    assert "developer, round 2 (not_addressed): next round" in second
    assert "#1 " not in third and "#2 (must): add a docstring" in third  # resolved: not shown
    assert "reviewer, round 2: mul still has no docstring" in third
    assert "developer, round 3 (fixed): docstring added now" in third
    assert env.hands.calls[2]["brief"].review_items == [
        "[#2] (must) — add a docstring\n  Reviewer, round 2: mul still has no docstring"]
    assert [e["payload"]["verdict"] for e in _events(env, rid, "review.verdict")] == [
        "changes_requested", "changes_requested", "approve"]  # verdict comes from open musts
    assert [x.status for x in ThreadStore(env.db, rid).threads(1)] == ["resolved", "resolved"]


def test_threads_off_is_identical(orch_env, ctx_factory):
    env = orch_env
    assert env.cfg.factory.review_threads is False  # ruling B: the fixture keeps today's flow
    assert load_config(REPO_ROOT / "config").factory.review_threads is True  # the default
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL, (1, 1): MUL}, reviews=[TWO_MUSTS, APPROVE])
    assert status == "done"

    def norm(text):
        return text.replace(sys.executable, "<PYTHON>").replace(str(env.tmp), "<TMP>")

    prompts = _reviewer_prompts(env)
    assert [norm(p) for p in prompts] == [_golden("reviewer_orch_1.txt"),
                                          _golden("reviewer_orch_2.txt")]
    assert [norm(c["brief"].render()) for c in env.hands.calls] == [
        _golden("brief_orch_1.txt"), _golden("brief_orch_2.txt")]
    art = env.cfg.factory.runs_dir / rid / "artifacts"
    assert (art / "review_1_1.json").read_text() == _golden("review_orch_1.json")
    assert (art / "review_1_2.json").read_text() == _golden("review_orch_2.json")
    assert (art / "task_1_state.json").read_text() == _golden("task_state_orch.json")
    assert json.dumps([e["payload"] for e in _events(env, rid, "review.verdict")], indent=2) == \
        _golden("verdict_events_orch.json")
    assert json.dumps([[e["summary"], e["payload"]] for e in _events(env, rid, "decision")],
                      indent=2) == _golden("decisions_orch.json")
    assert not [c for c in env.llm.calls if c["agent"] == "developer"]
    assert _rows(env.db, "review_threads") == [] and _rows(env.db, "review_replies") == []

    # the station and the brief on their own, for fixed inputs
    ctx = ctx_factory()
    ctx.llm.script["reviewer"] = [TWO_MUSTS, Review(verdict="approve", summary="ok")]
    diff = "diff --git a/calc/mul.py b/calc/mul.py\n+def mul(a, b):\n+    return a * b\n"
    run_reviewer(ctx, _utask(), _uspec(), diff, _gate(["tests/test_calc.py"]), "check naming",
                 "qwen3-coder", 1)
    run_reviewer(ctx, _utask(), _uspec(), diff, _gate(lint_ok=None), "", "qwen3-coder", 2)
    assert ctx.llm.calls[0]["messages"][0]["content"] == _golden("reviewer_unit_1.txt")
    assert ctx.llm.calls[1]["messages"][0]["content"] == _golden("reviewer_unit_2.txt")
    assert (ctx.art_dir / "review_1_1.json").read_text() == _golden("review_unit_1.json")
    assert (ctx.art_dir / "review_1_2.json").read_text() == _golden("review_unit_2.json")
    verdicts = [json.loads(e["payload_json"]) for e in ctx.db.query(
        "SELECT payload_json FROM events WHERE type='review.verdict' ORDER BY id")]
    assert json.dumps(verdicts, indent=2) == _golden("verdict_events_unit.json")
    full = TaskBrief(run_id="r", task_id=3, title="t", goal="g", acceptance=["AC-1: adds"],
                     contract=[ContractItem(id="C-1", kind="symbol", value="divide", detail="d")],
                     files={"a.py": "x = 1"}, repo_map_excerpt="a.py (python, 1 lines): x",
                     standards_rules=["be nice"],
                     skills=[SkillDoc(title="T", topic="feature", path="p")],
                     test_cmd="pytest -q", failure="boom",
                     review_items=["rename mul to multiply", "add a docstring"])
    assert full.render() == _golden("brief_unit_full.txt")
    assert json.dumps(full.to_json(), indent=2) == _golden("brief_unit_full.json")
    bare = TaskBrief(run_id="r", task_id=3, title="t", goal="g", acceptance=[], contract=[],
                     files={}, repo_map_excerpt="", standards_rules=[], skills=[], test_cmd=None,
                     failure=None)
    assert bare.render() == _golden("brief_unit_bare.txt")


def test_fresh_attempt_starts_clean(orch_env):
    env = orch_env
    _threads_on(env)
    env.hands.raise_on.add((1, 1))  # round 2's hands fail: the next attempt starts on a fresh branch
    rid, status = env.run(_plan(_task(1)), {(1, 0): MUL, (1, 2): MUL},
                          reviews=[TWO_MUSTS_LINED, APPROVE])
    assert status == "done"
    t = _tasks(env, rid)[1]
    assert t["status"] == "merged" and t["attempts"] == 1
    assert len(env.hands.calls[1]["brief"].review_items) == 2  # round 2 still saw the threads
    assert env.hands.calls[2]["brief"].review_items == []  # the fresh attempt: none
    assert not [c for c in env.llm.calls if c["agent"] == "developer"]  # nothing to answer
    assert "## Open review threads" not in _reviewer_prompts(env)[1]
    threads = ThreadStore(env.db, rid).threads(1)
    assert [(x.attempt, x.status) for x in threads] == [(0, "open"), (0, "open")]  # history
    assert [e["payload"]["verdict"] for e in _events(env, rid, "review.verdict")] == [
        "changes_requested", "approve"]


# ------------------------------------------------------------------ API

def test_review_threads_api(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir = tmp_path / "data"
    cfg.factory.runs_dir = tmp_path / "runs"
    app = create_app(cfg, recover=False)
    db = app.state.db
    db.insert("runs", id="r-1", created_at=now_iso(), status="done")
    store = ThreadStore(db, "r-1")
    (t2,) = store.add_items(2, 0, 1, [ReviewItem(severity="must", file="b.py", line=3, text="b")])
    (t1b,) = store.add_items(1, 1, 1, [ReviewItem(severity="should", text="later attempt")])
    (t1a,) = store.add_items(1, 0, 1, [ReviewItem(severity="must", text="first attempt")])
    store.add_reply(t1a.id, "developer", 2, "fixed it", "fixed")
    store.add_reply(t1a.id, "reviewer", 2, "not yet")
    store.set_github(t2.id, comment_id=7, url="https://github.com/o/r/pull/1#discussion_r7")
    ThreadStore(db, "r-other").add_items(1, 0, 1, [ReviewItem(severity="must", text="other run")])
    with TestClient(app) as c:
        got = c.get("/api/runs/r-1/review-threads").json()
        assert [(t["task_id"], t["attempt"], t["id"]) for t in got] == [
            (1, 0, t1a.id), (1, 1, t1b.id), (2, 0, t2.id)]
        first = got[0]
        assert first["status"] == "open" and first["severity"] == "must"
        assert [(r["author"], r["round"], r["status"], r["text"]) for r in first["replies"]] == [
            ("developer", 2, "fixed", "fixed it"), ("reviewer", 2, None, "not yet")]
        assert got[2]["gh_url"] == "https://github.com/o/r/pull/1#discussion_r7"
        assert got[2]["file"] == "b.py" and got[2]["line"] == 3 and got[2]["gh_comment_id"] == 7
        assert set(first) >= {"id", "task_id", "attempt", "opened_round", "severity", "file",
                              "line", "text", "status", "gh_comment_id", "gh_thread_id", "gh_url",
                              "replies"}
        only2 = c.get("/api/runs/r-1/review-threads", params={"task": 2}).json()
        assert [t["id"] for t in only2] == [t2.id]
        assert c.get("/api/runs/r-1/review-threads", params={"task": 9}).json() == []
        assert c.get("/api/runs/nope/review-threads").status_code == 404
