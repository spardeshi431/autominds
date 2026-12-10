import threading
import time

import pytest

from autominds.artifacts import Ambiguity
from autominds.human import HumanBroker
from autominds.stations.analyst import run_analyst
from tests.test_analyst import make_spec

JOIN_S = 10


def _run(db, run_id="r1"):
    db.insert("runs", id=run_id, created_at="t", status="running", human_inputs=0,
              external_inputs=0)
    return run_id


def _events(db, type_):
    return db.query("SELECT * FROM events WHERE type=?", (type_,))


def test_ask_returns_answer_from_other_thread(db, bus):
    rid = _run(db)
    broker = HumanBroker(db, bus, default_timeout_s=30, sleep=lambda s: time.sleep(0.05))

    def answer_later():
        time.sleep(0.2)
        row = db.one("SELECT id FROM human_questions WHERE run_id=?", (rid,))
        broker.answer(row["id"], "pg")

    t = threading.Thread(target=answer_later)
    t.start()
    assert broker.ask(rid, "analyst", "Which DB?", ["sqlite", "pg"], "sqlite") == "pg"
    t.join(JOIN_S)
    row = db.one("SELECT * FROM human_questions WHERE run_id=?", (rid,))
    assert row["status"] == "answered" and row["answer"] == "pg"
    assert db.one("SELECT human_inputs FROM runs WHERE id=?", (rid,))["human_inputs"] == 1
    assert len(_events(db, "human.question")) == 1 and len(_events(db, "human.answer")) == 1
    assert db.one("SELECT status FROM agent_state WHERE run_id=? AND agent='analyst'",
                  (rid,))["status"] != "waiting"


def test_ask_marks_agent_waiting_while_open(db, bus):
    rid = _run(db)
    seen = []

    def sleep(_):
        seen.append(db.one("SELECT status FROM agent_state WHERE run_id=? AND agent='analyst'",
                           (rid,))["status"])

    clock = iter(range(100))
    broker = HumanBroker(db, bus, 3, sleep=sleep, now=lambda: next(clock))
    broker.ask(rid, "analyst", "q?", [], "d")
    assert seen and set(seen) == {"waiting"}


def test_ask_times_out_to_default(db, bus):
    rid = _run(db)
    clock = {"t": 0.0}
    slept = []

    def sleep(s):
        slept.append(s)
        clock["t"] += s

    broker = HumanBroker(db, bus, default_timeout_s=180, sleep=sleep, now=lambda: clock["t"])
    assert broker.ask(rid, "analyst", "Which DB?", ["sqlite", "pg"], "sqlite") == "sqlite"
    assert slept and slept[0] == 1 and len(slept) == 180
    row = db.one("SELECT * FROM human_questions WHERE run_id=?", (rid,))
    assert row["status"] == "timed_out" and row["answer"] == "sqlite"
    assert db.one("SELECT human_inputs FROM runs WHERE id=?", (rid,))["human_inputs"] == 0
    assert len(_events(db, "human.timeout")) == 1


def test_explicit_timeout_overrides_default(db, bus):
    rid = _run(db)
    clock = {"t": 0.0}
    broker = HumanBroker(db, bus, 180, sleep=lambda s: clock.update(t=clock["t"] + s),
                         now=lambda: clock["t"])
    assert broker.ask(rid, "x", "q", [], "d", timeout_s=5) == "d"
    assert clock["t"] == 5


def test_answer_on_closed_question_raises(db, bus):
    rid = _run(db)
    clock = {"t": 0.0}
    broker = HumanBroker(db, bus, 2, sleep=lambda s: clock.update(t=clock["t"] + s),
                         now=lambda: clock["t"])
    broker.ask(rid, "x", "q", [], "d")
    qid = db.one("SELECT id FROM human_questions")["id"]
    with pytest.raises(ValueError):
        broker.answer(qid, "late")
    with pytest.raises(ValueError):
        broker.answer(999, "nope")
    assert db.one("SELECT status FROM human_questions")["status"] == "timed_out"


def test_blocking_ambiguity_times_out_to_default_in_analyst(ctx_factory):
    amb = [Ambiguity(question="Which DB?", blocking=True, default="sqlite", options=["sqlite", "pg"],
                     critical="unclear_goal"),
           Ambiguity(question="Page size?", blocking=False, default="20")]
    ctx = ctx_factory({"analyst": [make_spec(ambiguities=amb)]})
    clock = {"t": 0.0}
    ctx.human = HumanBroker(ctx.db, ctx.bus, 180, sleep=lambda s: clock.update(t=clock["t"] + s),
                            now=lambda: clock["t"])
    spec = run_analyst(ctx, "p", "c")
    assert "Which DB? → sqlite" in spec.assumptions and "Page size? → 20" in spec.assumptions
    rows = ctx.db.query("SELECT question, status FROM human_questions")
    assert [(r["question"], r["status"]) for r in rows] == [("Which DB?", "timed_out")]


def test_record_human_intervention_counts_and_logs(db, bus):
    from autominds.human import record_human_intervention
    db.insert("runs", id="r-x", created_at="t", status="running", human_inputs=0)
    record_human_intervention(db, bus, "r-x", "resume", "cli")
    assert db.one("SELECT human_inputs AS n FROM runs WHERE id='r-x'")["n"] == 1
    ev = db.one("SELECT summary, payload_json FROM events WHERE run_id='r-x'")
    assert ev["summary"] == "human intervention: resume" and '"via": "cli"' in ev["payload_json"]
