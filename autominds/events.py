"""Audit event bus: every event goes to the DB and to runs/<run_id>/events.jsonl."""
from __future__ import annotations

import json
import threading
from enum import StrEnum
from pathlib import Path
from typing import Literal

from autominds.db import DB, now_iso

_jsonl_lock = threading.Lock()


class EventType(StrEnum):
    RUN_CREATED = "run.created"
    RUN_STARTED = "run.started"
    RUN_FINISHED = "run.finished"
    RUN_FAILED = "run.failed"
    RUN_PAUSED = "run.paused"
    RUN_ABORTED = "run.aborted"
    STATION_ENTER = "station.enter"
    STATION_EXIT = "station.exit"
    LLM_CALL = "llm.call"
    TOOL_COMMAND = "tool.command"
    TOOL_DENIED = "tool.denied"
    HANDS_STEP = "hands.step"
    ARTIFACT_WRITTEN = "artifact.written"
    TASK_STATUS = "task.status"
    GATE_RESULT = "gate.result"
    REVIEW_VERDICT = "review.verdict"
    DECISION = "decision"
    HUMAN_QUESTION = "human.question"
    HUMAN_ANSWER = "human.answer"
    HUMAN_TIMEOUT = "human.timeout"
    CHANGE_REQUEST_RECEIVED = "change_request.received"
    CHANGE_REQUEST_APPLIED = "change_request.applied"
    REPLAN = "replan"
    GIT_COMMIT = "git.commit"
    GIT_MERGE = "git.merge"
    GIT_PUSH = "git.push"
    GIT_PUSH_FAILED = "git.push_failed"
    DELIVERY_REQUESTED = "delivery.requested"
    DELIVERY_APPROVED = "delivery.approved"
    DELIVERY_REJECTED = "delivery.rejected"
    DELIVERY_SUCCEEDED = "delivery.succeeded"
    DELIVERY_FAILED = "delivery.failed"
    DELIVERY_STOPPED = "delivery.stopped"
    STATUS_POST = "status.post"
    CHECKPOINT = "checkpoint"
    CLOCK_PHASE = "clock.phase"
    RETRY = "retry"
    FALLBACK = "fallback"
    ESCALATION = "escalation"
    ERROR = "error"
    WATCHDOG_RESTART = "watchdog.restart"
    GITHUB_SYNC_FAILED = "github.sync_failed"


class EventBus:
    def __init__(self, db: DB, runs_dir: Path):
        self.db = db
        self.runs_dir = Path(runs_dir)

    def emit(self, run_id: str, type: EventType | str, actor: str, summary: str,
             task_id: int | None = None, **payload) -> int:
        type_str = str(type.value if isinstance(type, EventType) else type)
        ts = now_iso()
        eid = self.db.insert(
            "events", run_id=run_id, ts=ts, actor=actor, type=type_str, task_id=task_id,
            summary=summary, payload_json=json.dumps(payload, default=str),
        )
        line = json.dumps(
            {"id": eid, "run_id": run_id, "ts": ts, "actor": actor, "type": type_str,
             "task_id": task_id, "summary": summary, "payload": payload},
            default=str,
        )
        run_dir = self.runs_dir / run_id
        with _jsonl_lock:
            run_dir.mkdir(parents=True, exist_ok=True)
            with open(run_dir / "events.jsonl", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return eid

    def set_agent(self, run_id: str, agent: str, status: Literal["idle", "working", "waiting"],
                  step: str = "", task_id: int | None = None, model_key: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO agent_state(run_id, agent, status, task_id, step, model_key, updated_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(run_id, agent) DO UPDATE SET "
            "status=excluded.status, task_id=excluded.task_id, step=excluded.step, "
            "model_key=excluded.model_key, updated_at=excluded.updated_at",
            (run_id, agent, status, task_id, step, model_key, now_iso()),
        )
