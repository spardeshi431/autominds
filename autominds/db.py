"""SQLite store: a connection per thread, WAL mode, rows as dicts."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path


def now_iso() -> str:
    """UTC ISO-8601 timestamp, used for every timestamp in the system."""
    return datetime.now(timezone.utc).isoformat()


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
    id TEXT PRIMARY KEY, created_at TEXT, status TEXT, repo_url TEXT, target_branch TEXT,
    problem TEXT, workdir TEXT, current_station TEXT, freeze_at TEXT, checkpoint_at TEXT,
    human_inputs INT DEFAULT 0, external_inputs INT DEFAULT 0, push_failing INT DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS tasks(
    run_id TEXT, id INT, title TEXT, kind TEXT, goal TEXT, spec_json TEXT, status TEXT,
    attempts INT DEFAULT 0, review_rounds INT DEFAULT 0, model_key TEXT, branch TEXT,
    blocked_reason TEXT, merged_sha TEXT, PRIMARY KEY(run_id, id)
);
CREATE TABLE IF NOT EXISTS stations(
    id INTEGER PRIMARY KEY, run_id TEXT, name TEXT, task_id INT, status TEXT,
    started_at TEXT, ended_at TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, run_id TEXT, ts TEXT, actor TEXT, type TEXT, task_id INT,
    summary TEXT, payload_json TEXT
);
CREATE TABLE IF NOT EXISTS llm_calls(
    id INTEGER PRIMARY KEY, run_id TEXT, agent TEXT, task_id INT, model_key TEXT, provider TEXT,
    ts_start TEXT, latency_ms INT, prompt_tokens INT, completion_tokens INT, tokens_estimated INT,
    cost_usd REAL, provider_cost_usd REAL, status TEXT, error TEXT, stream INT,
    request_json TEXT, response_json TEXT
);
CREATE TABLE IF NOT EXISTS tool_commands(
    id INTEGER PRIMARY KEY, run_id TEXT, agent TEXT, task_id INT, ts TEXT, cmd TEXT, cwd TEXT,
    exit_code INT, duration_ms INT, timed_out INT, output_tail TEXT
);
CREATE TABLE IF NOT EXISTS agent_state(
    run_id TEXT, agent TEXT, status TEXT, task_id INT, step TEXT, model_key TEXT, updated_at TEXT,
    PRIMARY KEY(run_id, agent)
);
CREATE TABLE IF NOT EXISTS human_questions(
    id INTEGER PRIMARY KEY, run_id TEXT, asked_by TEXT, question TEXT, options_json TEXT,
    default_answer TEXT, status TEXT, answer TEXT, asked_at TEXT, deadline TEXT, answered_at TEXT
);
CREATE TABLE IF NOT EXISTS change_requests(
    id INTEGER PRIMARY KEY, run_id TEXT, text TEXT, source TEXT, status TEXT,
    received_at TEXT, applied_at TEXT, spec_version INT
);
CREATE TABLE IF NOT EXISTS status_posts(
    id INTEGER PRIMARY KEY, run_id TEXT, ts TEXT, url TEXT, payload_json TEXT,
    http_status INT, error TEXT
);
CREATE TABLE IF NOT EXISTS test_runs(
    id INTEGER PRIMARY KEY, run_id TEXT, task_id INT, phase TEXT, passed INT, failed INT,
    errors INT, skipped INT, total INT, failing_json TEXT, parsed_from TEXT, ts TEXT
);
CREATE TABLE IF NOT EXISTS commits(
    id INTEGER PRIMARY KEY, run_id TEXT, task_id INT, sha TEXT, message TEXT, branch TEXT,
    pushed INT, ts TEXT
);
CREATE TABLE IF NOT EXISTS artifacts(
    run_id TEXT, name TEXT, path TEXT, kind TEXT, updated_at TEXT, PRIMARY KEY(run_id, name)
);
CREATE TABLE IF NOT EXISTS bench_results(
    id INTEGER PRIMARY KEY, problem TEXT, profile TEXT, run_id TEXT, hidden_passed INT,
    hidden_total INT, tokens INT, cost_usd REAL, duration_s REAL, ts TEXT
);
CREATE TABLE IF NOT EXISTS probe_results(
    id INTEGER PRIMARY KEY, model_key TEXT, check_name TEXT, score REAL, latency_ms INT,
    tokens INT, ts TEXT
);
CREATE TABLE IF NOT EXISTS review_threads(
    id INTEGER PRIMARY KEY, run_id TEXT, task_id INT, attempt INT, opened_round INT,
    severity TEXT, file TEXT, line INT, text TEXT, status TEXT, gh_comment_id INT,
    gh_thread_id TEXT, gh_url TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS review_replies(
    id INTEGER PRIMARY KEY, thread_id INT, author TEXT, round INT, text TEXT, status TEXT,
    gh_comment_id INT, gh_url TEXT, ts TEXT
);
CREATE TABLE IF NOT EXISTS deliveries(
    id INTEGER PRIMARY KEY, run_id TEXT, kind TEXT, environment TEXT, status TEXT,
    requested_at TEXT, requested_by TEXT, decided_at TEXT, decided_by TEXT, detail_json TEXT,
    result_json TEXT
);
CREATE TABLE IF NOT EXISTS auth_sessions(
    id TEXT PRIMARY KEY, sub TEXT, email TEXT, name TEXT, picture TEXT, access_token TEXT,
    refresh_token TEXT, expires_at TEXT, checked_at TEXT, created_at TEXT, last_seen TEXT
);
"""


ADDED_COLUMNS = [("change_requests", "spec_version", "INT"), ("probe_results", "run_id", "TEXT"),
                 ("runs", "options_json", "TEXT"), ("tasks", "base_sha", "TEXT"),
                 ("tasks", "head_sha", "TEXT"), ("tasks", "reviewed_at", "TEXT"), ("llm_calls", "prompt_name", "TEXT"),
                 ("human_questions", "answered_by", "TEXT"), ("runs", "github_repo", "TEXT"),
                 ("tasks", "pr_number", "INT"), ("tasks", "pr_url", "TEXT"),
                 ("tasks", "remote_branch", "TEXT"),
                 # 'abort' or 'pause' asked for a running run; kept across a restart
                 ("runs", "stop_requested", "TEXT"),
                 ("probe_results", "error", "TEXT"), ("probe_results", "context", "INT")]


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._lock = threading.Lock()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.row_factory = lambda cur, row: {
                d[0]: v for d, v in zip(cur.description, row)
            }
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
            with self._lock:
                self._conns.append(conn)
        return conn

    def close(self) -> None:
        """Close every connection opened so far (all threads)."""
        with self._lock:
            conns, self._conns = self._conns, []
        for c in conns:
            c.close()
        self._local = threading.local()

    def migrate(self) -> None:
        conn = self._conn()
        conn.executescript(SCHEMA)
        for table, column, decl in ADDED_COLUMNS:  # columns added after a database was created
            if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        conn.commit()

    # every write is its own transaction: committed, or rolled back when it fails, so a failed
    # write never leaves the write lock held for the other threads
    def execute(self, sql: str, params: tuple | dict = ()) -> None:
        conn = self._conn()
        with conn:
            conn.execute(sql, params)

    def insert(self, table: str, **cols) -> int:
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        conn = self._conn()
        with conn:
            cur = conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})",
                               tuple(cols.values()))
        return cur.lastrowid

    def update(self, table: str, where: dict, **cols) -> int:
        set_sql = ", ".join(f"{k}=?" for k in cols)
        where_sql = " AND ".join(f"{k}=?" for k in where)
        conn = self._conn()
        with conn:
            cur = conn.execute(
                f"UPDATE {table} SET {set_sql} WHERE {where_sql}",
                (*cols.values(), *where.values()),
            )
        return cur.rowcount

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict]:
        return self._conn().execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> dict | None:
        return self._conn().execute(sql, params).fetchone()
