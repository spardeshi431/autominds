"""Per-agent transcript: LLM calls, commands, coding-agent steps and key events, in time order."""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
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
SHORT_MAX = 2_000          # event summary, command cwd
MAX_TOOL_CALLS = 50
ITEM_BUDGET = 200_000      # characters in one llm_call item
HANDS_MAX_LINES, HANDS_MAX_BYTES = 20_000, 20_000_000
CURSOR_SLACK = timedelta(hours=1)  # an llm_call is sorted by completion, at most this after its start
HANDS_AGENT = "developer"
LLM_LIGHT_COLS = ("id, ts_start, latency_ms, agent, task_id, model_key, prompt_name, status, "
                  "error, prompt_tokens, completion_tokens")
_HANDS_FILE = re.compile(r"^task-(\d+)-(\d+)\.jsonl$")  # mini-swe *.traj.json is not read


class BadCursor(ValueError):
    pass


def _utc(ts: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC) if dt else None


def _iso(dt: datetime | None) -> str:
    return (dt or datetime.fromtimestamp(0, UTC)).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _cap(value, flags: list[bool], limit: int = CONTENT_MAX):
    """Strings are cut at `limit`; `flags` collects whether anything was cut."""
    text = "" if value is None else str(value)
    if len(text) > limit:
        flags.append(True)
        return text[:limit]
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


def _cap_tool_calls(calls: list, flags: list[bool], limit: int = CONTENT_MAX) -> list:
    if len(calls) > MAX_TOOL_CALLS:
        flags.append(True)
        calls = calls[:MAX_TOOL_CALLS]
    out = []
    for tc in calls:
        fn = tc.get("function") if isinstance(tc, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
            tc = {**tc, "function": {**fn, "arguments": _cap(fn["arguments"], flags, limit)}}
        elif not isinstance(tc, dict):
            tc = _cap(tc, flags, limit)
        out.append(tc)
    return out


def _fit_budget(item: dict) -> None:
    """Keep one llm_call within ITEM_BUDGET characters: oldest messages are cut first."""
    msgs, tcs = item["messages"], item["tool_calls"]
    args = [fn for tc in tcs if isinstance(tc, dict) and isinstance(fn := tc.get("function"), dict)
            and isinstance(fn.get("arguments"), str)]
    over = (sum(len(m["content"]) for m in msgs) + len(item["reply"])
            + sum(len(f["arguments"]) for f in args)) - ITEM_BUDGET
    if over <= 0:
        return
    item["truncated"] = True
    for m in msgs:
        cut = min(len(m["content"]), over)
        m["content"] = m["content"][:len(m["content"]) - cut]
        over -= cut
        if over <= 0:
            return
    cut = min(len(item["reply"]), over)
    item["reply"] = item["reply"][:len(item["reply"]) - cut]
    over -= cut
    for f in args:
        if over <= 0:
            return
        cut = min(len(f["arguments"]), over)
        f["arguments"] = f["arguments"][:len(f["arguments"]) - cut]
        over -= cut


def _llm_fill(item: dict, heavy: dict, bodies: bool = True) -> None:
    """The prompt, reply and tool calls of one call. `bodies=False` is the light form of a list
    page: no messages (only their count), the reply and each tool call's arguments cut at
    SHORT_MAX; `truncated` is set when anything was cut, so a client knows to fetch the call."""
    flags: list[bool] = []
    request = _loads(heavy["request_json"])
    raw = request.get("messages") if isinstance(request, dict) else None
    if not bodies:
        item["messages"] = None
        item["message_count"] = sum(1 for m in raw or [] if isinstance(m, dict))
        text, tool_calls = _reply(_loads(heavy["response_json"]))
        item["reply"] = _cap(text, flags, SHORT_MAX)
        item["tool_calls"] = _cap_tool_calls(tool_calls, flags, SHORT_MAX)
        item["truncated"] = bool(flags)
        return
    item["messages"] = [
        {"role": str(m.get("role", "")), "content": _cap(_content_text(m.get("content")), flags)}
        for m in raw or [] if isinstance(m, dict)]
    text, tool_calls = _reply(_loads(heavy["response_json"]))
    item["reply"] = _cap(text, flags)
    item["tool_calls"] = _cap_tool_calls(tool_calls, flags)
    item["truncated"] = bool(flags)
    _fit_budget(item)


def _llm_light(row: dict) -> dict:
    start = _utc(row["ts_start"])
    done = start + timedelta(milliseconds=row["latency_ms"] or 0) if start else None
    return {"kind": "llm_call", "id": row["id"], "ts": _iso(done), "ts_start": _iso(start) if start else None,
                "agent": row["agent"], "task_id": row["task_id"], "model_key": row["model_key"],
                "prompt_name": row["prompt_name"], "tokens_in": row["prompt_tokens"],
                "tokens_out": row["completion_tokens"], "latency_ms": row["latency_ms"],
                "status": row["status"], "error": row["error"], "truncated": False}


def _command_light(row: dict) -> dict:
    flags: list[bool] = []
    return {"kind": "command", "id": row["id"], "ts": _iso(_utc(row["ts"])), "agent": row["agent"],
                "task_id": row["task_id"], "cwd": _cap(row["cwd"], flags, SHORT_MAX),
                "exit_code": row["exit_code"], "duration_ms": row["duration_ms"], "truncated": bool(flags)}


def _command_fill(item: dict, heavy: dict) -> None:
    flags: list[bool] = []
    item["cmd"] = _cap(heavy["cmd"], flags)
    item["output_tail"] = _cap(heavy["output_tail"], flags)
    item["truncated"] = item["truncated"] or bool(flags)


def _event_light(row: dict) -> dict:
    flags: list[bool] = []
    return {"kind": "event", "id": row["id"], "ts": _iso(_utc(row["ts"])), "agent": row["actor"],
                "task_id": row["task_id"], "event_type": row["type"],
                "summary": _cap(row["summary"], flags, SHORT_MAX), "truncated": bool(flags)}


def _step_fields(event: dict) -> dict | None:
    part = event.get("part")
    part = part if isinstance(part, dict) else {}
    kind = event.get("type")
    flags: list[bool] = []
    if kind == "text":
        out = {"step": "text", "text": _cap(part.get("text"), flags)}
    elif kind == "tool_use":
        state = part.get("state")
        args = state.get("input", {}) if isinstance(state, dict) else {}
        if len(json.dumps(args, default=str)) > CONTENT_MAX:
            args = _cap(json.dumps(args, default=str), flags)
        out = {"step": "tool_use", "tool": part.get("tool"), "input": args}
    elif kind == "step_finish":
        tokens = part.get("tokens")
        tokens = tokens if isinstance(tokens, dict) else {}
        out = {"step": "step_finish", "tokens_in": _int(tokens.get("input")),
                   "tokens_out": _int(tokens.get("output")), "tokens_total": _int(tokens.get("total"))}
    else:
        return None
    return {**out, "truncated": bool(flags)}


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _hands_lines(path: Path, state: dict):
    """Yield (line_no, event, ts|None) for the readable lines of a transcript file, streaming,
    within HANDS_MAX_LINES / HANDS_MAX_BYTES; `state["capped"]` is set when the file was cut."""
    read = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f):
                read += len(line)
                if n >= HANDS_MAX_LINES or read > HANDS_MAX_BYTES:
                    state["capped"] = True
                    return
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        continue
                    stamp = event.get("timestamp")
                    dt = None
                    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                        dt = datetime.fromtimestamp(stamp / 1000, UTC)
                    elif stamp is not None:
                        continue
                except (ValueError, TypeError, OverflowError, OSError, RecursionError):
                    continue
                yield n, event, dt
    except OSError:
        return


def _hands_files(hands_dir: Path, task: int | None):
    if not hands_dir.is_dir():
        return
    for path in sorted(hands_dir.iterdir()):
        m = _HANDS_FILE.match(path.name)
        if m and (task is None or int(m[1]) == task):
            yield path, int(m[1]), int(m[2])


def _hands_items(hands_dir: Path, task: int | None, fallback: datetime) -> list[dict]:
    items: list[dict] = []
    for path, tid, attempt in _hands_files(hands_dir, task):
        state: dict = {}
        rows = []
        for n, event, dt in _hands_lines(path, state):
            fields = _step_fields(event)
            if fields is not None:
                rows.append((n, fields, dt))
        first = next((dt for _, _, dt in rows if dt), None) or fallback
        current, file_items = first, []
        for n, fields, dt in rows:  # an untimestamped line inherits the line before it
            current = dt or current
            file_items.append(dict(
                kind="agent_step", id=tid * 10**9 + attempt * 10**6 + n, agent=HANDS_AGENT,
                task_id=tid, attempt=attempt, ts=_iso(current), **fields))
        if state.get("capped") and file_items:
            file_items[-1]["truncated"] = True
        items += file_items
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


def _event_wanted(type_: str) -> bool:
    return type_ in EVENT_TYPES or type_.startswith(EVENT_PREFIXES)


def _light(db: DB, run_id: str, agent: str | None, task: int | None, since: datetime | None):
    """Light rows (no request/response/output bodies) of every DB source, as sortable items."""
    out: list[dict] = []
    specs = (
        ("llm_calls", "agent", "ts_start", _llm_light, CURSOR_SLACK, LLM_LIGHT_COLS),
        ("tool_commands", "agent", "ts", _command_light, timedelta(0),
         "id, ts, agent, task_id, cwd, exit_code, duration_ms"),
        ("events", "actor", "ts", _event_light, timedelta(0),
         f"id, ts, actor, type, task_id, substr(summary, 1, {SHORT_MAX + 1}) AS summary"))
    for table, acol, tscol, make, slack, cols in specs:
        sql, args = f"SELECT {cols} FROM {table} WHERE run_id=?", [run_id]
        if agent is not None:
            sql += f" AND {acol}=?"
            args.append(agent)
        if task is not None:
            sql += " AND task_id=?"
            args.append(task)
        if since is not None:  # coarse: the exact cursor comparison happens on the merged items
            sql += f" AND ({tscol} IS NULL OR {tscol} >= ?)"
            args.append((since - slack - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S"))
        if table == "events":
            marks = ",".join("?" for _ in EVENT_TYPES)
            sql += f" AND (type IN ({marks}) OR substr(type, 1, 15)='change_request.')"
            args += sorted(EVENT_TYPES)
        out += [make(r) for r in db.query(sql, tuple(args))]
    return out


def _fill_heavy(db: DB, items: list[dict], bodies: bool = True) -> None:
    def llm_fill(item: dict, heavy: dict) -> None:
        _llm_fill(item, heavy, bodies)

    for kind, table, cols, fill in (
            ("llm_call", "llm_calls", "id, request_json, response_json", llm_fill),
            ("command", "tool_commands", "id, cmd, output_tail", _command_fill)):
        by_id = {i["id"]: i for i in items if i["kind"] == kind}
        if not by_id:
            continue
        marks = ",".join("?" for _ in by_id)
        for row in db.query(f"SELECT {cols} FROM {table} WHERE id IN ({marks})", tuple(by_id)):
            fill(by_id[row["id"]], row)


def transcript(db: DB, runs_dir: Path, run_id: str, agent: str | None = None,
               task: int | None = None, after: str | None = None,
               limit: int = LIMIT_DEFAULT, bodies: bool = True) -> list[dict]:
    cursor = _parse_cursor(after) if after else None
    limit = max(1, min(limit, LIMIT_MAX))
    since = _utc(after.split("|")[0]) if after else None
    items = _light(db, run_id, agent, task, since)
    if agent in (None, HANDS_AGENT):
        run = db.one("SELECT created_at FROM runs WHERE id=?", (run_id,)) or {}
        fallback = _utc(run.get("created_at")) or datetime.fromtimestamp(0, UTC)
        items += _hands_items(runs_dir / run_id / "hands", task, fallback)
    items.sort(key=_key)
    if cursor:
        items = [i for i in items if _key(i) > cursor]
    items = items[:limit]
    _fill_heavy(db, items, bodies)
    for i in items:
        i["cursor"] = f"{i['ts']}|{i['kind']}|{i['id']}"
    return items


def transcript_call(db: DB, run_id: str, call_id: int) -> dict | None:
    """One LLM call of the run, filled exactly as `transcript(bodies=True)` returns it; None
    when the call does not belong to the run."""
    row = db.one(f"SELECT {LLM_LIGHT_COLS} FROM llm_calls WHERE id=? AND run_id=?", (call_id, run_id))
    if row is None:
        return None
    item = _llm_light(row)
    _fill_heavy(db, [item])
    item["cursor"] = f"{item['ts']}|{item['kind']}|{item['id']}"
    return item


def _count_steps(hands_dir: Path) -> int:
    return sum(1 for path, _, _ in _hands_files(hands_dir, None)
               for _, event, _ in _hands_lines(path, {})
               if event.get("type") in ("text", "tool_use", "step_finish"))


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
    steps = _count_steps(runs_dir / run_id / "hands")
    if steps:
        row(HANDS_AGENT)["steps"] = steps
    return sorted(seen.values(), key=lambda a: a["agent"])
