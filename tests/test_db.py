import pytest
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


def test_migrate_adds_spec_version_to_old_change_requests(tmp_path):
    import sqlite3

    from autominds.db import DB
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE change_requests(id INTEGER PRIMARY KEY, run_id TEXT, text TEXT, "
                 "source TEXT, status TEXT, received_at TEXT, applied_at TEXT)")
    conn.execute("INSERT INTO change_requests(run_id, text) VALUES ('r', 'kept')")
    conn.commit()
    conn.close()
    d = DB(path)
    d.migrate()
    d.migrate()  # idempotent
    row = d.one("SELECT text, spec_version FROM change_requests")
    d.close()
    assert row == {"text": "kept", "spec_version": None}


def test_migrate_adds_run_id_to_old_probe_results(tmp_path):
    import sqlite3

    from autominds.db import DB
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE probe_results(id INTEGER PRIMARY KEY, model_key TEXT, check_name TEXT, "
                 "score REAL, latency_ms INT, tokens INT, ts TEXT)")
    conn.commit()
    conn.close()
    d = DB(path)
    d.migrate()
    d.migrate()
    assert "run_id" in {r["name"] for r in d.query("PRAGMA table_info(probe_results)")}
    d.close()


def test_migrate_adds_run_option_and_task_sha_columns_to_an_old_database(tmp_path):
    import sqlite3

    from autominds.db import DB
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE runs(id TEXT PRIMARY KEY, created_at TEXT, status TEXT)")
    conn.execute("CREATE TABLE tasks(run_id TEXT, id INT, title TEXT, status TEXT, "
                 "merged_sha TEXT, PRIMARY KEY(run_id, id))")
    conn.execute("INSERT INTO runs VALUES ('r-old', 't', 'done')")
    conn.execute("INSERT INTO tasks VALUES ('r-old', 1, 'kept', 'merged', 'abc')")
    conn.commit()
    conn.close()
    d = DB(path)
    d.migrate()
    d.migrate()  # idempotent
    assert "options_json" in {r["name"] for r in d.query("PRAGMA table_info(runs)")}
    assert {"base_sha", "head_sha", "reviewed_at"} <= {
        r["name"] for r in d.query("PRAGMA table_info(tasks)")}
    assert d.one("SELECT status, options_json FROM runs") == {"status": "done",
                                                               "options_json": None}
    assert d.one("SELECT title, merged_sha, base_sha, head_sha, reviewed_at FROM tasks") == {
        "title": "kept", "merged_sha": "abc", "base_sha": None, "head_sha": None,
        "reviewed_at": None}
    d.close()


def test_failed_write_leaves_no_open_transaction(db):
    """A1-M1: a failing write must not hold the write lock for every other thread."""
    import sqlite3
    db.insert("runs", id="r1", created_at="t", status="created")
    with pytest.raises(sqlite3.IntegrityError):
        db.insert("runs", id="r1", created_at="t", status="created")
    assert not db._conn().in_transaction
    with pytest.raises(sqlite3.OperationalError):
        db.execute("UPDATE nope SET x=1")
    assert not db._conn().in_transaction
    db.update("runs", {"id": "r1"}, status="running")
    assert db.one("SELECT status FROM runs")["status"] == "running"
