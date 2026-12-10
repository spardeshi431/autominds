"""Per-agent transcript: LLM calls, commands, coding-agent steps and key events, in time order."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from autominds.db import DB

CONTENT_MAX = 20_000
LIMIT_DEFAULT, LIMIT_MAX = 500, 2000
KIND_RANK = {"event": 0, "llm_call": 1, "command": 2, "agent_step": 3}
EVENT_TYPES = frozenset({
    "station.enter", "station.exit", "gate.result", "review.verdict", "decision", "error",
    "escalation", "fallback", "task.status", "human.question", "human.answer", "human.timeout",
    "git.merge"})
EVENT_PREFIXES = ("change_request.",)
HANDS_AGENT = "developer"
_HANDS_FILE = re.compile(r"^task-(\d+)-(\d+)\.jsonl$")  # mini-swe *.traj.json is not read


class BadCursor(ValueError):
    pass


def _utc(ts: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc) if dt else None


def _iso(dt: datetime | None) -> str:
    return (dt or datetime.fromtimestamp(0, timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _cap(value, flags: list[bool]):
    """Strings are cut at CONTENT_MAX; `flags` collects whether anything was cut."""
    text = "" if value is None else str(value)
    if len(text) > CONTENT_MAX:
        flags.append(True)
        return text[:CONTENT_MAX]
    return text


def _loads(text: str | None):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _content_text(content) -> str:
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) for p in content
                         if isinstance(p, dict) and p.get("type", "text") == "text")
    return "" if content is None else str(content)


def _reply(response) -> tuple[str, list]:
    if not isinstance(response, dict):
        return "", []
    if "choices" in response:  # a non-stream completion
        try:
            msg = response["choices"][0].get("message") or {}
        except (IndexError, AttributeError, TypeError):
            return "", []
    else:  # the shape a streamed call is stored in: {content, tool_calls}
        msg = response
    return _content_text(msg.get("content")), list(msg.get("tool_calls") or [])


def _llm_item(row: dict) -> dict:
    flags: list[bool] = []
    request = _loads(row["request_json"])
    raw = request.get("messages") if isinstance(request, dict) else None
    messages = [{"role": str(m.get("role", "")), "content": _cap(_content_text(m.get("content")), flags)}
                for m in raw or [] if isinstance(m, dict)]
    text, tool_calls = _reply(_loads(row["response_json"]))
    return dict(
        kind="llm_call", id=row["id"], agent=row["agent"], task_id=row["task_id"],
        model_key=row["model_key"], prompt_name=row["prompt_name"], messages=messages,
        reply=_cap(text, flags), tool_calls=tool_calls, tokens_in=row["prompt_tokens"],
        tokens_out=row["completion_tokens"], latency_ms=row["latency_ms"], status=row["status"],
        error=row["error"], truncated=bool(flags))


def _command_item(row: dict) -> dict:
    flags: list[bool] = []
    return dict(kind="command", id=row["id"], agent=row["agent"], task_id=row["task_id"],
                cmd=_cap(row["cmd"], flags), cwd=row["cwd"], exit_code=row["exit_code"],
                duration_ms=row["duration_ms"], output_tail=_cap(row["output_tail"], flags),
                truncated=bool(flags))


def _event_item(row: dict) -> dict:
    return dict(kind="event", id=row["id"], agent=row["actor"], task_id=row["task_id"],
                event_type=row["type"], summary=row["summary"])


def _event_wanted(type_: str) -> bool:
    return type_ in EVENT_TYPES or type_.startswith(EVENT_PREFIXES)


def _step_fields(event: dict) -> dict | None:
    part = event.get("part") or {}
    kind = event.get("type")
    flags: list[bool] = []
    if kind == "text":
        out = dict(step="text", text=_cap(part.get("text"), flags))
    elif kind == "tool_use":
        state = part.get("state") or {}
        args = state.get("input", {})
        if len(json.dumps(args, default=str)) > CONTENT_MAX:
            args = _cap(json.dumps(args, default=str), flags)
        out = dict(step="tool_use", tool=part.get("tool"), input=args)
    elif kind == "step_finish":
        tokens = part.get("tokens") or {}
        out = dict(step="step_finish", tokens_in=tokens.get("input"),
                   tokens_out=tokens.get("output"), tokens_total=tokens.get("total"))
    else:
        return None
    return {**out, "truncated": bool(flags)}


def _hands_items(hands_dir: Path, task: int | None) -> list[dict]:
    items: list[dict] = []
    if not hands_dir.is_dir():
        return items
    for path in sorted(hands_dir.iterdir()):
        m = _HANDS_FILE.match(path.name)
        if not m or (task is not None and int(m[1]) != task):
            continue
        tid, attempt = int(m[1]), int(m[2])
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            mtime = path.stat().st_mtime
        except OSError:
            continue
        for n, line in enumerate(lines):
            event = _loads(line)
            fields = _step_fields(event) if isinstance(event, dict) else None
            if fields is None:
                continue
            stamp = event.get("timestamp")
            if isinstance(stamp, (int, float)):
                dt = datetime.fromtimestamp(stamp / 1000, timezone.utc)
            else:  # no timestamp: file mtime, lines kept in order a microsecond apart
                dt = datetime.fromtimestamp(mtime - (len(lines) - n) / 1e6, timezone.utc)
            items.append(dict(
                kind="agent_step", id=tid * 10**9 + attempt * 10**6 + n, agent=HANDS_AGENT,
                task_id=tid, attempt=attempt, ts=_iso(dt), **fields))
    return items


def _key(item: dict) -> tuple:
    return item["ts"], KIND_RANK[item["kind"]], item["id"]


def _parse_cursor(after: str) -> tuple:
    try:
        ts, kind, id_ = after.split("|")
        dt = _utc(ts)
        if dt is None or kind not in KIND_RANK:
            raise ValueError
        return _iso(dt), KIND_RANK[kind], int(id_)
    except ValueError:
        raise BadCursor(f"bad cursor {after!r}") from None


def _where(run_id: str, agent: str | None, task: int | None, agent_col: str):
    sql, args = " WHERE run_id=?", [run_id]
    if agent is not None:
        sql += f" AND {agent_col}=?"
        args.append(agent)
    if task is not None:
        sql += " AND task_id=?"
        args.append(task)
    return sql, args


def transcript(db: DB, runs_dir: Path, run_id: str, agent: str | None = None,
               task: int | None = None, after: str | None = None,
               limit: int = LIMIT_DEFAULT) -> list[dict]:
    cursor = _parse_cursor(after) if after else None
    limit = max(1, min(limit, LIMIT_MAX))
    items: list[dict] = []
    for table, col, ts_col, make in (("llm_calls", "agent", "ts_start", _llm_item),
                                     ("tool_commands", "agent", "ts", _command_item),
                                     ("events", "actor", "ts", _event_item)):
        sql, args = _where(run_id, agent, task, col)
        for row in db.query(f"SELECT * FROM {table}{sql}", tuple(args)):
            if table == "events" and not _event_wanted(row["type"]):
                continue
            items.append({**make(row), "ts": _iso(_utc(row[ts_col]))})
    if agent in (None, HANDS_AGENT):
        items += _hands_items(runs_dir / run_id / "hands", task)
    items.sort(key=_key)
    if cursor:
        items = [i for i in items if _key(i) > cursor]
    items = items[:limit]
    for i in items:
        i["cursor"] = f"{i['ts']}|{i['kind']}|{i['id']}"
    return items


def transcript_agents(db: DB, runs_dir: Path, run_id: str) -> list[dict]:
    seen: dict[str, dict] = {}

    def row(name: str) -> dict:
        return seen.setdefault(name, {"agent": name, "calls": 0, "commands": 0, "steps": 0})

    for r in db.query("SELECT agent, COUNT(*) n FROM llm_calls WHERE run_id=? GROUP BY agent", (run_id,)):
        if r["agent"]:
            row(r["agent"])["calls"] = r["n"]
    for r in db.query("SELECT agent, COUNT(*) n FROM tool_commands WHERE run_id=? GROUP BY agent", (run_id,)):
        if r["agent"]:
            row(r["agent"])["commands"] = r["n"]
    for r in db.query("SELECT actor, type FROM events WHERE run_id=? GROUP BY actor, type", (run_id,)):
        if r["actor"] and _event_wanted(r["type"]):
            row(r["actor"])
    steps = len(_hands_items(runs_dir / run_id / "hands", None))
    if steps:
        row(HANDS_AGENT)["steps"] = steps
    return sorted(seen.values(), key=lambda a: a["agent"])
