import json


def test_emit_writes_row_and_jsonl(bus, db, tmp_path):
    eid = bus.emit("r1", "decision", "planner", "chose A", task_id=3, reason="because")
    row = db.one("SELECT * FROM events WHERE id=?", (eid,))
    assert row["type"] == "decision" and row["task_id"] == 3
    assert json.loads(row["payload_json"]) == {"reason": "because"}
    lines = (tmp_path / "runs" / "r1" / "events.jsonl").read_text().splitlines()
    last = json.loads(lines[-1])
    assert last["id"] == eid and last["type"] == "decision"
    assert last["payload"]["reason"] == "because"


def test_emit_accepts_enum(bus, db):
    from autominds.events import EventType
    eid = bus.emit("r1", EventType.RUN_CREATED, "api", "hi")
    assert db.one("SELECT type FROM events WHERE id=?", (eid,))["type"] == "run.created"


def test_set_agent_upserts(bus, db):
    bus.set_agent("r1", "dev", "working", step="one")
    bus.set_agent("r1", "dev", "idle", step="two")
    rows = db.query("SELECT * FROM agent_state")
    assert len(rows) == 1 and rows[0]["step"] == "two" and rows[0]["status"] == "idle"
