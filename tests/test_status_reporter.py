import json
import time

import httpx
import respx

from autominds.config import StatusCfg, load_config
from autominds.db import now_iso
from autominds.status_reporter import StatusReporter
from tests.conftest import REPO_ROOT

RUN = "r-1"
URL = "https://status.test/hook"


def _seed(db):
    db.insert("runs", id=RUN, created_at=now_iso(), status="running", current_station="developer",
              human_inputs=0, external_inputs=0, push_failing=0)
    for i in range(1, 8):
        db.insert("tasks", run_id=RUN, id=i, title="cleaning costs" if i == 3 else f"t{i}",
                  status="merged" if i < 3 else ("gating" if i == 3 else "pending"))
    db.insert("test_runs", run_id=RUN, phase="gate", passed=14, failed=2, errors=0, skipped=0,
              total=16, ts=now_iso())
    db.insert("llm_calls", run_id=RUN, prompt_tokens=1, completion_tokens=1, cost_usd=0.84)


def _cfg(**kw):
    base = load_config(REPO_ROOT / "config").status.model_dump()
    return StatusCfg(**{**base, "enabled": True, "url": URL, **kw})


def test_payload_renders_slide_example(db, bus):
    _seed(db)
    payload = StatusReporter(_cfg(), db, bus, RUN).build_payload()
    assert payload["team"] == "AutoMinds"
    assert payload["task"] == "3 of 7 · cleaning costs"
    assert payload["tests"] == "14 of 16 passing"
    assert payload["cost"] == "$0.84"
    assert payload["stuck_on"] == "nothing" and payload["commits"] == "0"
    assert payload["percent_complete"] == "34"  # 10 + 85 * 2 merged / 7 tasks


@respx.mock
def test_post_failure_logged_not_raised(db, bus):
    _seed(db)
    respx.post(URL).mock(return_value=httpx.Response(500))
    assert StatusReporter(_cfg(), db, bus, RUN).post_once() == 500
    row = db.one("SELECT * FROM status_posts WHERE run_id=?", (RUN,))
    assert row["http_status"] == 500 and row["url"] == URL
    assert json.loads(row["payload_json"])["team"] == "AutoMinds"
    assert db.one("SELECT 1 FROM events WHERE type='status.post'") is not None


@respx.mock
def test_network_error_and_bad_template_never_raise(db, bus):
    _seed(db)
    respx.post(URL).mock(side_effect=httpx.ConnectError("down"))
    cfg = _cfg(fields={"ok": "{{ m.commits }}", "bad": "{{ m.nope }}"})
    assert StatusReporter(cfg, db, bus, RUN).post_once() is None
    row = db.one("SELECT * FROM status_posts WHERE run_id=?", (RUN,))
    assert row["http_status"] is None and "ConnectError" in row["error"] and "bad:" in row["error"]
    assert json.loads(row["payload_json"]) == {"ok": "0", "bad": ""}


@respx.mock
def test_form_body_and_headers(db, bus):
    _seed(db)
    route = respx.post(URL).mock(return_value=httpx.Response(200))
    cfg = _cfg(body_format="form", headers={"X-Key": "k"}, fields={"commits": "{{ m.commits }}"})
    assert StatusReporter(cfg, db, bus, RUN).post_once() == 200
    req = route.calls[0].request
    assert req.content == b"commits=0" and req.headers["x-key"] == "k"


def test_disabled_reporter_posts_nothing(db, bus):
    _seed(db)
    thread = StatusReporter(StatusCfg(**{**_cfg().model_dump(), "enabled": False}), db, bus,
                            RUN).start()
    thread.join(2)
    assert not thread.is_alive() and db.query("SELECT * FROM status_posts") == []


@respx.mock
def test_start_posts_periodically_and_once_more_at_the_end(db, bus):
    _seed(db)
    respx.post(URL).mock(return_value=httpx.Response(200))
    reporter = StatusReporter(_cfg(interval_s=0), db, bus, RUN, poll_s=0.05)
    thread = reporter.start()
    deadline = time.monotonic() + 3
    while len(db.query("SELECT 1 FROM status_posts")) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    db.execute("UPDATE tasks SET status='merged' WHERE run_id=?", (RUN,))  # A2-I8: 100% = all merged
    # 100% also needs a passing final QA (metrics read its `qa.result` summary)
    db.insert("events", run_id=RUN, ts=now_iso(), actor="qa", type="qa.result", task_id=None,
              summary="final QA", payload_json=json.dumps(
                  {"rows": [{"ac": "AC-1", "status": "covered"}], "mapped": True, "gaps": [],
                   "suite": {"passed": 16, "failed": 0, "errors": 0, "exit_code": 0}}))
    db.update("runs", {"id": RUN}, status="done")
    thread.join(3)
    assert not thread.is_alive()
    posts = db.query("SELECT payload_json FROM status_posts ORDER BY id")
    assert len(posts) >= 3 and json.loads(posts[-1]["payload_json"])["percent_complete"] == "100"
