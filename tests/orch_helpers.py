import json
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from autominds.artifacts import AcceptanceCriterion, Plan, PlanTask, Review, ReviewItem, Spec
from autominds.config import load_config
from autominds.db import DB
from autominds.events import EventBus
from autominds.orchestrator import Orchestrator
from autominds.stations import scout
from autominds.workspace.detect import Commands
from tests.conftest import FIXTURES, REPO_ROOT, make_git_repo
from tests.fakes import FakeLLM
from tests.fakes_hands import FakeHands

TIMEOUT = 120
KOLKATA = ZoneInfo("Asia/Kolkata")
MORNING = datetime(2026, 12, 12, 10, 0, tzinfo=KOLKATA)  # well before every phase boundary


def morning_now():
    """A tz-aware clock that starts at 10:00 on the buildathon day and ticks in real time."""
    t0 = time.monotonic()
    return lambda: MORNING + timedelta(seconds=time.monotonic() - t0)

MUL = {"calc/mul.py": "def mul(a, b):\n    return a * b\n",
       "tests/test_mul.py": "from calc.mul import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"}
SUB = {"calc/sub.py": "def sub(a, b):\n    return a - b\n",
       "tests/test_sub.py": "from calc.sub import sub\n\n\ndef test_sub():\n    assert sub(5, 3) == 2\n"}
# BROKEN_ADD differs in size from the original: a same-size rewrite within one second would
# reuse the stale .pyc compiled by the previous gate run
BROKEN_ADD = {"calc/ops.py": "def add(a, b):\n    return a - b - 1\n"}
GOOD_ADD = {"calc/ops.py": "def add(a, b):\n    return a + b\n"}
APPROVE = Review(verdict="approve", summary="ok")
CHANGES = Review(verdict="changes_requested", summary="no",
                 items=[ReviewItem(severity="must", text="rename mul to multiply")])


def _task(i, deps=(), kind="feature", files=("calc/ops.py",), new_files=()):
    return PlanTask(id=i, title=f"task {i}", kind=kind, goal=f"goal {i}", acceptance=[f"AC-{i}"],
                    contract_items=[], files=list(files), new_files=list(new_files),
                    tests_to_add=[f"test {i}"], depends_on=list(deps))


def _plan(*tasks):
    return Plan(tasks=list(tasks))


def _spec(plan):
    return Spec(summary="calc extensions", contract=[],
                acceptance=[AcceptanceCriterion(id=f"AC-{t.id}", text=t.title) for t in plan.tasks])


def _detect(repo: Path) -> Commands:
    return Commands(stack="python", install=None,
                    test=f"{sys.executable} -m pytest -q --junitxml=.autominds/junit.xml",
                    test_report=".autominds/junit.xml")


@pytest.fixture
def orch_env(tmp_path, monkeypatch):
    monkeypatch.setattr(scout, "detect_commands", _detect)
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.runs_dir = tmp_path / "runs"
    cfg.factory.data_dir = tmp_path / "data"
    # the fixture's clock is the event day: finish after the report instead of waiting for
    # late change requests until the wind-down (tests of that wait turn it back on)
    cfg.factory.await_change_requests = False
    # the existing scripts predate review threads (no developer replies scripted): keep today's
    # review flow; the thread tests turn it back on
    cfg.factory.review_threads = False
    db = DB(tmp_path / "orch.db")
    db.migrate()
    bus = EventBus(db, cfg.factory.runs_dir)
    src = make_git_repo(FIXTURES / "pyrepo", tmp_path / "src")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", src, str(remote)], check=True,
                   capture_output=True)
    env = SimpleNamespace(cfg=cfg, db=db, bus=bus, remote=remote, tmp=tmp_path,
                          llm=FakeLLM({}), hands=FakeHands({}))
    env.ladder = cfg.models.ladder("developer")
    env.orch = Orchestrator(cfg, db, bus, gateway=None, hands=env.hands,
                            gateway_url="http://gateway.test", llm_factory=lambda run_id: env.llm,
                            now=morning_now())
    env.orch.auto_retry_wait_s = 0  # A2-I4 retries a failed step at once in tests (no minute wait)

    # the pipeline tests predate push approvals: their runs start with an approved push, so the
    # target is pushed as before (tests of the approval itself set env.approve_pushes = False)
    env.approve_pushes = True

    def create(plan, reviews=None, repo_url=None, spec=None, options=None):
        env.llm.script.update({
            "scout": ["repo context"], "analyst": [spec or _spec(plan)], "planner": [plan],
            "reviewer": list(reviews) if reviews is not None else [APPROVE] * len(plan.tasks)})
        rid = env.orch.create_run("extend calc", str(repo_url or remote), options=options)
        if env.approve_pushes:
            from tests.delivery_helpers import approve_push
            approve_push(env.db, rid)
        return rid

    def run(plan, script, **kw):
        env.hands.script.update(script)
        rid = create(plan, **kw)
        env.orch.start(rid)
        return rid, env.orch.wait(rid, timeout_s=TIMEOUT)

    env.create, env.run = create, run
    yield env
    for t in list(env.orch._threads.values()):
        t.join(TIMEOUT)
    db.close()


def _events(env, rid, type_):
    return [dict(e, payload=json.loads(e["payload_json"])) for e in env.db.query(
        "SELECT * FROM events WHERE run_id=? AND type=? ORDER BY id", (rid, type_))]


def _tasks(env, rid):
    return {r["id"]: r for r in env.db.query("SELECT * FROM tasks WHERE run_id=?", (rid,))}
