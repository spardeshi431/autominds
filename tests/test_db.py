import threading

from autominds.db import now_iso

TABLES = {
    "runs", "tasks", "stations", "events", "llm_calls", "tool_commands",
    "agent_state", "human_questions", "change_requests", "status_posts",
    "test_runs", "commits", "artifacts", "bench_results", "probe_results",
}


def test_migrate_creates_all_tables(db):
    db.migrate()  # idempotent
    names = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names


def test_insert_update_query_roundtrip(db):
    db.insert("runs", id="r1", created_at=now_iso(), status="created")
    assert db.update("runs", {"id": "r1"}, status="running") == 1
    assert db.one("SELECT status FROM runs WHERE id=?", ("r1",))["status"] == "running"
    assert db.one("SELECT * FROM runs WHERE id=?", ("nope",)) is None
    db.execute("UPDATE runs SET status=? WHERE id=?", ("done", "r1"))
    assert db.query("SELECT status FROM runs") == [{"status": "done"}]


def test_db_usable_from_threads(db):
    def work(n):
        for i in range(50):
            db.insert("events", run_id="r1", ts=now_iso(), actor=f"t{n}", type="decision",
                      summary=str(i), payload_json="{}")

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert db.one("SELECT COUNT(*) AS c FROM events")["c"] == 200
