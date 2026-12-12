"""Human-question broker: every question is logged, counted, and times out to a default."""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timedelta

from autominds.db import DB, now_iso
from autominds.events import EventBus, EventType
from autominds.stops import STOPS, StopSwitch

POLL_S = 1


class QuestionCancelled(Exception):
    """The run was aborted or paused while a question waited for an answer."""


class HumanBroker:
    def __init__(self, db: DB, bus: EventBus, default_timeout_s: int,
                 sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.monotonic, stops: StopSwitch = STOPS):
        self.db, self.bus, self.default_timeout_s = db, bus, default_timeout_s
        self._sleep, self._now, self._stops = sleep, now, stops

    def ask(self, run_id: str, asked_by: str, question: str, options: list[str], default: str,
            timeout_s: int | None = None) -> str:
        timeout = self.default_timeout_s if timeout_s is None else timeout_s
        asked = datetime.now().astimezone()
        qid = self.db.insert(
            "human_questions", run_id=run_id, asked_by=asked_by, question=question,
            options_json=json.dumps(options), default_answer=default, status="open",
            asked_at=asked.isoformat(timespec="seconds"),
            deadline=(asked + timedelta(seconds=timeout)).isoformat(timespec="seconds"))
        self.bus.emit(run_id, EventType.HUMAN_QUESTION, asked_by, f"question: {question}",
                      question_id=qid, question=question, options=options, default=default,
                      timeout_s=timeout)
        self.bus.set_agent(run_id, asked_by, "waiting", "waiting for human")
        start = self._now()
        while True:
            row = self.db.one("SELECT status, answer, answered_by FROM human_questions WHERE id=?", (qid,))
            if row["status"] == "answered":
                self.db.execute("UPDATE runs SET human_inputs=COALESCE(human_inputs, 0)+1 "
                                "WHERE id=?", (run_id,))
                self.bus.emit(run_id, EventType.HUMAN_ANSWER, "human", f"answer: {row['answer']}",
                              question_id=qid, answer=row["answer"],
                              **({"by": row["answered_by"]} if row["answered_by"] else {}))
                self.bus.set_agent(run_id, asked_by, "working", "resumed after human answer")
                return row["answer"]
            if self._stops.stopped(run_id):  # an abort or pause does not wait out the timeout
                if self.db.update("human_questions", {"id": qid, "status": "open"},
                                  status="expired", answered_at=now_iso()):
                    raise QuestionCancelled(f"run {run_id} stopped while question {qid} waited")
                continue  # answered in the same instant: take that answer
            if self._now() - start >= timeout:
                # lose the race to a concurrent answer() -> loop again and take that answer
                if self.db.update("human_questions", {"id": qid, "status": "open"},
                                  status="timed_out", answer=default, answered_at=now_iso()):
                    self.bus.emit(run_id, EventType.HUMAN_TIMEOUT, asked_by,
                                  f"no answer in {timeout}s, using default: {default}",
                                  question_id=qid, default=default)
                    self.bus.set_agent(run_id, asked_by, "working", "resumed with default")
                    return default
                continue
            self._sleep(POLL_S)

    def answer(self, question_id: int, answer: str, by: str | None = None) -> None:
        changed = self.db.update("human_questions", {"id": question_id, "status": "open"},
                                 status="answered", answer=answer, answered_at=now_iso(),
                                 answered_by=by)
        if not changed:
            raise ValueError(f"question {question_id} is not open")


def record_human_intervention(db: DB, bus: EventBus, run_id: str, action: str, via: str,
                             by: str | None = None) -> None:
    """A human stepping in by hand (pause/resume/abort) counts against autonomy."""
    db.execute("UPDATE runs SET human_inputs=COALESCE(human_inputs, 0)+1 WHERE id=?", (run_id,))
    bus.emit(run_id, EventType.DECISION, "human", f"human intervention: {action}",
             action=action, via=via, **({"by": by} if by else {}))
