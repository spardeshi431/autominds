"""Reporter: write REPORT.md. Every number is queried from the DB (or a recorded artifact)."""
from __future__ import annotations

import json
from pathlib import Path

from autominds.prompts import render
from autominds.runoptions import RunOptions
from autominds.stations.base import RunContext

AGENT = "reporter"
SUMMARY_WORDS = 150
CELL_CHARS = 160
DECISIONS_SHOWN = 200
SKIPPED = "_skipped (run option)_"


def _cell(value) -> str:
    text = "" if value is None else str(value)
    text = " ".join(text.split()).replace("|", "\\|")
    return text if len(text) <= CELL_CHARS else text[:CELL_CHARS - 1] + "…"


def _table(headers: list[str], rows: list[list]) -> list[str]:
    if not rows:
        return ["_none_", ""]
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows]
    return out + [""]


def _artifact_json(ctx: RunContext, name: str):
    try:
        return json.loads(ctx.read_artifact(name))
    except (FileNotFoundError, ValueError):
        return None


def _secs(start: str | None, end: str | None) -> str:
    from datetime import datetime
    try:
        return f"{(datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds():.1f}"
    except (TypeError, ValueError):
        return ""


def _summary(ctx: RunContext, facts: dict) -> str:
    try:
        prompt = render("reporter", facts=json.dumps(facts, indent=2, default=str))
        text = ctx.llm.text(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                            prompt_name="reporter")
        words = str(text).split()
        return " ".join(words[:SUMMARY_WORDS]) if words else "Summary unavailable."
    except Exception:  # noqa: BLE001 - a missing narrative never blocks the report
        return "Summary unavailable."


def run_report(ctx: RunContext) -> Path:
    ctx.agent(AGENT, "working", "writing report")
    try:
        return _report(ctx)
    finally:
        ctx.agent(AGENT, "idle")


def _report(ctx: RunContext) -> Path:
    q, rid = ctx.db.query, ctx.run_id
    run = ctx.db.one("SELECT * FROM runs WHERE id=?", (rid,)) or {}
    tasks = q("SELECT * FROM tasks WHERE run_id=? ORDER BY id", (rid,))
    tests = q("SELECT * FROM test_runs WHERE run_id=? AND phase IN ('baseline','final') "
              "AND id IN (SELECT MAX(id) FROM test_runs WHERE run_id=? GROUP BY phase) "
              "ORDER BY phase='final'", (rid, rid))
    commits = q("SELECT * FROM commits WHERE run_id=? ORDER BY id", (rid,))
    by_agent = q("SELECT COALESCE(agent,'?') AS k, COUNT(*) AS calls, "
                 "COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(completion_tokens),0) AS c, "
                 "COALESCE(SUM(cost_usd),0) AS cost FROM llm_calls WHERE run_id=? GROUP BY k ORDER BY k", (rid,))
    by_model = q("SELECT COALESCE(model_key,'?') AS k, COUNT(*) AS calls, "
                 "COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(completion_tokens),0) AS c, "
                 "COALESCE(SUM(cost_usd),0) AS cost FROM llm_calls WHERE run_id=? GROUP BY k ORDER BY k", (rid,))
    total = ctx.db.one("SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS p, "
                       "COALESCE(SUM(completion_tokens),0) AS c, COALESCE(SUM(cost_usd),0) AS cost "
                       "FROM llm_calls WHERE run_id=?", (rid,))
    questions = q("SELECT * FROM human_questions WHERE run_id=? ORDER BY id", (rid,))
    crs = q("SELECT * FROM change_requests WHERE run_id=? ORDER BY id", (rid,))
    decisions = q("SELECT ts, actor, summary FROM events WHERE run_id=? AND type='decision' "
                  "ORDER BY id LIMIT ?", (rid, DECISIONS_SHOWN))
    stations = q("SELECT * FROM stations WHERE run_id=? ORDER BY id", (rid,))
    acceptance, deploy = _artifact_json(ctx, "acceptance.json"), _artifact_json(ctx, "deploy.json")
    options = RunOptions.from_json(run.get("options_json"))
    skipped = options.skipped_stations()
    statuses: dict[str, int] = {}
    for t in tasks:
        statuses[t["status"]] = statuses.get(t["status"], 0) + 1
    total_tokens = total["p"] + total["c"]
    facts = {"problem": run.get("problem"), "target_branch": run.get("target_branch"),
             "tasks_by_status": statuses, "tests": {t["phase"]: {k: t[k] for k in
                                                                  ("passed", "failed", "errors", "total")}
                                                    for t in tests},
             "commits": len(commits), "total_tokens": total_tokens,
             "total_cost_usd": round(total["cost"], 6), "deploy": deploy,
             "acceptance": None if acceptance is None else [
                 {"ac": r["ac"], "status": r["status"]} for r in acceptance["rows"]],
             "change_request_statuses": [c["status"] for c in crs],
             "run_options": options.summary(ctx.cfg), "skipped_stations": skipped}
    out = [f"# AutoMinds run report: {rid}", "",
           f"Problem: {_cell(run.get('problem'))}", "",
           f"Target branch: `{run.get('target_branch')}` | Repo: {run.get('repo_url')} | "
           f"Created: {run.get('created_at')}", "",
           f"Run options: {options.summary(ctx.cfg)}", ""]
    if skipped:
        out += [f"Skipped by run options: {', '.join(skipped)}", ""]
    out += ["## Summary", "", _summary(ctx, facts), "", "## Tasks", ""]
    out += [f"Total: {len(tasks)} ({', '.join(f'{n} {s}' for s, n in sorted(statuses.items())) or 'none'})", ""]
    out += _table(["ID", "Title", "Kind", "Status", "Attempts", "Review rounds", "Model", "Blocked reason"],
                  [[t["id"], t["title"], t["kind"], t["status"], t["attempts"], t["review_rounds"],
                    t["model_key"], t["blocked_reason"]] for t in tasks])
    prs = [t for t in tasks if t.get("pr_url")]
    if prs:  # review on GitHub
        out += ["## Pull requests", ""]
        out += _table(["Task", "Title", "Pull request", "Status"],
                      [[t["id"], t["title"], f"[#{t['pr_number']}]({t['pr_url']})", t["status"]]
                       for t in prs])
    out += ["## Tests (baseline vs final)", ""]
    out += _table(["Phase", "Passed", "Failed", "Errors", "Skipped", "Total"],
                  [[t["phase"], t["passed"], t["failed"], t["errors"], t["skipped"], t["total"]]
                   for t in tests])
    out += ["## Acceptance", ""]
    if acceptance is None:
        out += [SKIPPED if "final_qa" in skipped else "_not run_", ""]
    else:
        covered = sum(1 for r in acceptance["rows"] if r["status"] == "covered")
        out += [f"Covered: {covered} of {len(acceptance['rows'])}"
                + ("" if acceptance.get("mapped", True) else " (the test mapping failed)"), ""]
        out += _table(["AC", "Status", "Covered by"],
                      [[r["ac"], r["status"], ", ".join(r["covered_by"])] for r in acceptance["rows"]])
    out += ["## Commits", ""]
    out += _table(["SHA", "Task", "Branch", "Pushed", "Message"],
                  [[(c["sha"] or "")[:8], c["task_id"], c["branch"], bool(c["pushed"]),
                    (c["message"] or "").splitlines()[0] if c["message"] else ""] for c in commits])
    out += ["## Tokens & Cost", "",
            f"Total tokens: {total_tokens} (prompt {total['p']}, completion {total['c']})", "",
            f"Total cost (USD): {total['cost']:.6f}", "", f"LLM calls: {total['calls']}", "",
            "### By agent", ""]
    row = lambda r: [r["k"], r["calls"], r["p"], r["c"], f"{r['cost']:.6f}"]  # noqa: E731
    head = ["Name", "Calls", "Prompt tokens", "Completion tokens", "Cost (USD)"]
    out += _table(head, [row(r) for r in by_agent]) + ["### By model", ""]
    out += _table(head, [row(r) for r in by_model])
    out += ["## Human inputs", "",
            f"Questions asked: {len(questions)} | human inputs: {run.get('human_inputs') or 0} | "
            f"external inputs: {run.get('external_inputs') or 0}", ""]
    out += _table(["ID", "Asked by", "Status", "Question", "Answer"],
                  [[x["id"], x["asked_by"], x["status"], x["question"], x["answer"]] for x in questions])
    out += ["## Change requests", ""]
    out += _table(["ID", "Status", "Source", "Spec version", "Received", "Applied", "Text"],
                  [[c["id"], c["status"], c["source"], c["spec_version"], c["received_at"],
                    c["applied_at"], c["text"]] for c in crs])
    out += ["## Decisions", ""]
    out += _table(["Time", "Actor", "Decision"], [[d["ts"], d["actor"], d["summary"]] for d in decisions])
    out += ["## Deploy", ""]
    if deploy is None:
        out += [SKIPPED if "deploy" in skipped else "_not run_", ""]
    else:
        out += [f"- Method: {deploy['method']}", f"- URL: {deploy.get('url') or 'n/a'}",
                f"- Healthy: {deploy['healthy']}", f"- Detail: {_cell(deploy.get('detail'))}", ""]
    out += ["## Timeline", ""]
    out += _table(["Station", "Task", "Status", "Started", "Ended", "Seconds"],
                  [[s["name"], s["task_id"], s["status"], s["started_at"], s["ended_at"],
                    _secs(s["started_at"], s["ended_at"])] for s in stations])
    return ctx.write_artifact("REPORT.md", "\n".join(out))
