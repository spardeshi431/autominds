"""Compare a finished bench run with the problem's reference solution, to triage factory vs model.

    .venv/bin/python scripts/compare_run.py <lane dir> <run id> [--diff]

Prints: the hidden result and failing tests; per task its attempts, review rounds, gate failure
reasons, tokens and minutes; change-request handling; then file-level diff stats of the factory's
final branch and of reference.patch against the starting repo. --diff also prints the factory's
diff of the files the reference touches.
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _q(c, sql, *a):
    return c.execute(sql, a).fetchall()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True).stdout


def _patch_stats(patch: str) -> dict[str, tuple[int, int]]:
    stats: dict[str, list[int]] = {}
    cur = None
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:]
            stats.setdefault(cur, [0, 0])
        elif cur and line.startswith("+") and not line.startswith("+++"):
            stats[cur][0] += 1
        elif cur and line.startswith("-") and not line.startswith("---"):
            stats[cur][1] += 1
    return {k: (a, d) for k, (a, d) in stats.items()}


def main(lane: Path, run_id: str, show_diff: bool) -> None:
    c = sqlite3.connect(f"file:{lane / 'data' / 'autominds.db'}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    run = _q(c, "SELECT * FROM runs WHERE id=?", run_id)[0]
    bench = _q(c, "SELECT * FROM bench_results WHERE run_id=?", run_id)
    problem = bench[0]["problem"] if bench else None
    hidden = _q(c, "SELECT * FROM test_runs WHERE run_id=? AND phase='hidden'", run_id)
    print(f"# {run_id} {problem} status={run['status']}")
    if bench:
        b = bench[0]
        print(f"hidden {b['hidden_passed']}/{b['hidden_total']}  tokens {b['tokens']}  "
              f"{b['duration_s'] / 60:.1f} min")
    if hidden:
        for f in json.loads(hidden[0]["failing_json"] or "[]"):
            print(f"  FAIL {f}")
    print("\n## tasks")
    for t in _q(c, "SELECT * FROM tasks WHERE run_id=? ORDER BY id", run_id):
        tok = _q(c, "SELECT COALESCE(SUM(prompt_tokens+completion_tokens),0) t, "
                    "COALESCE(SUM(latency_ms),0)/60000.0 m FROM llm_calls WHERE run_id=? AND task_id=?",
                 run_id, t["id"])[0]
        print(f"- {t['id']} [{t['kind']}] {t['status']} a{t['attempts']} r{t['review_rounds']} "
              f"{tok['t'] // 1000}k tok {tok['m']:.1f} llm-min: {t['title']}")
        if t["blocked_reason"]:
            print(f"    blocked: {t['blocked_reason'][:200]}")
        for (s,) in _q(c, "SELECT summary FROM events WHERE run_id=? AND task_id=? AND "
                          "type='gate.result' AND summary LIKE 'gate failed%'", run_id, t["id"]):
            pass
        art = lane / "runs" / run_id / "artifacts" / f"gate_{t['id']}.json"
        if art.is_file():
            g = json.loads(art.read_text())
            if not g.get("passed"):
                print(f"    last gate: {'; '.join(g.get('reasons', []))[:240]}")
        for (s,) in _q(c, "SELECT summary FROM events WHERE run_id=? AND task_id=? AND "
                          "type='review.verdict'", run_id, t["id"]):
            print(f"    review: {s[:200]}")
    print("\n## change requests / plan")
    for ts, typ, s in _q(c, "SELECT ts, type, summary FROM events WHERE run_id=? AND type IN "
                            "('change_request.received','change_request.applied','replan',"
                            "'clock.phase','escalation','human.question')", run_id):
        print(f"  {ts[11:19]} {typ}: {s[:140]}")
    if not problem:
        return
    pdir = ROOT / "bench" / "problems" / problem
    evals = sorted((lane / "runs" / "bench-src").glob(f"{problem}-*/eval"))
    clone = next((e for e in reversed(evals) if run_id in _git(e, "log", "--format=%B", "-50")
                  or True), None)
    ref = (pdir / "reference.patch").read_text() if (pdir / "reference.patch").is_file() else ""
    if clone is None:
        print("no eval clone found")
        return
    base = _git(clone, "rev-list", "--max-parents=0", "HEAD").split()[0]
    fac = _git(clone, "diff", base, "HEAD", "--", ".", ":(exclude)hidden_tests",
               ":(exclude)package-lock.json")
    fs, rs = _patch_stats(fac), _patch_stats(ref)
    print(f"\n## diff vs start (factory: {clone})")
    print(f"{'file':<58} {'factory +/-':>12} {'reference +/-':>14}")
    for f in sorted(set(fs) | set(rs)):
        a = f"{fs[f][0]}/{fs[f][1]}" if f in fs else "-"
        b = f"{rs[f][0]}/{rs[f][1]}" if f in rs else "-"
        print(f"{f[:58]:<58} {a:>12} {b:>14}")
    if show_diff:
        for f in rs:
            print(f"\n### factory diff: {f}")
            print(_git(clone, "diff", base, "HEAD", "--", f)[:6000])


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--diff"]
    main(Path(args[0]), args[1], "--diff" in sys.argv)
    _ = re  # kept for ad-hoc filters
