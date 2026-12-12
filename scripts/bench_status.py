"""One-screen status of bench lanes: run, station, tasks, tokens per agent, cut-off and failed calls.

    .venv/bin/python scripts/bench_status.py <data dir or autominds.db> [...]  [--events N]
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path


def _db(arg: str) -> sqlite3.Connection:
    p = Path(arg)
    if p.is_dir():
        p = p / "autominds.db"
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def _finish(resp: str | None) -> str | None:
    try:
        return (json.loads(resp or "null") or {}).get("choices", [{}])[0].get("finish_reason")
    except (ValueError, AttributeError, IndexError):
        return None


def show(arg: str, events: int) -> None:
    c = _db(arg)
    print(f"## {arg}")
    for b in c.execute("SELECT problem, profile, run_id, hidden_passed, hidden_total, tokens, "
                       "duration_s FROM bench_results ORDER BY id"):
        print(f"  RESULT {b['problem']:<22} {b['profile']:<10} {b['hidden_passed']}/{b['hidden_total']}"
              f"  {b['tokens']:>9} tok  {b['duration_s'] / 60:5.1f} min  {b['run_id']}")
    for run in c.execute("SELECT id, status, current_station, created_at FROM runs ORDER BY created_at"):
        rid = run["id"]
        tasks = " ".join(f"{t['id']}:{t['status']}/a{t['attempts']}/r{t['review_rounds']}"
                         for t in c.execute("SELECT id, status, attempts, review_rounds FROM tasks "
                                            "WHERE run_id=? ORDER BY id", (rid,)))
        print(f"  {rid} {run['status']} @{run['current_station']} | {tasks}")
        cut = err = 0
        per: dict[str, list[int]] = {}
        for r in c.execute("SELECT agent, prompt_tokens, completion_tokens, latency_ms, status, "
                           "response_json FROM llm_calls WHERE run_id=?", (rid,)):
            a = per.setdefault(r["agent"], [0, 0, 0])
            a[0] += 1
            a[1] += (r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0)
            a[2] += (r["latency_ms"] or 0) // 1000
            err += r["status"] != "ok"
            cut += _finish(r["response_json"]) == "length"
        usage = ", ".join(f"{k} {n}x/{t // 1000}k/{s}s" for k, (n, t, s) in sorted(per.items()))
        print(f"    calls: {usage} | failed {err} | cut-off {cut}")
        for e in list(c.execute("SELECT ts, actor, type, summary FROM events WHERE run_id=? "
                                "ORDER BY id DESC LIMIT ?", (rid, events)))[::-1]:
            print(f"    {e['ts'][11:19]} {e['actor']:<12} {e['type']:<18} {(e['summary'] or '')[:110]}")


if __name__ == "__main__":
    args = sys.argv[1:]
    n = 4
    if "--events" in args:
        i = args.index("--events")
        n = int(args[i + 1])
        del args[i:i + 2]
    for a in args:
        show(a, n)
