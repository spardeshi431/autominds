"""Hand-in: FACTORY.md and factory-logs/ on the target branch, committed by the factory itself.

The run is judged from its trail in the repository: FACTORY.md (how the factory works, how it
tested its own work, the decisions it made and why, where it got stuck and what people did) and
factory-logs/ (agent logs and the prompts they were given). Both are built from the run's own
records, without a model call, and every secret value is redacted before anything is written.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from autominds.prompts import all_prompt_texts
from autominds.stations.base import RunContext
from autominds.workspace.shell import _SECRET_NAME

FACTORY_MD = "FACTORY.md"
LOGS_DIR = "factory-logs"
MESSAGE_CHARS = 20_000  # of one message or reply in an agent log
AGENT_LOG_BYTES = 6_000_000  # per agent file; later calls keep their numbers but not their text
SCREENSHOTS_MAX = 40
ARTIFACT_MAX_BYTES = 2_000_000
LIST_MAX = 40
REDACTED = "[redacted]"
_TOKEN_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bft_[A-Za-z0-9_\-]{16,}"),
    re.compile(r"nvapi-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
)
_KEEP_PREFIX_PATTERNS = (
    re.compile(r"(_authToken=)\S+"),
    re.compile(r"((?:Authorization|authorization)[\"']?\s*[:=]\s*[\"']?Bearer\s+)[^\s\"']+"),
    re.compile(r"(https?://[^/\s:@]+:)[^/\s@]+(@)"),
)
# decisions that are bookkeeping rather than choices
_ROUTINE = ("final push", "checkpoint", "pushed ", "resume:", "commands re-detected",
            "hand-in")
STATIONS = (
    ("scout", ("clones the repo, maps its structure and detects the install, lint, type check, "
              "test, build and run commands; starts a throwaway Postgres when the repo needs one")),
    ("standards", "turns the engineering standards into a checklist for the reviewer"),
    ("analyst", ("turns the problem statement into acceptance criteria and an exact contract; "
                "lists what is unclear and asks a person or decides on purpose")),
    ("planner", "splits the spec into small dependent tasks"),
    ("developer", "a coding agent writes the code and tests of one task on its own branch"),
    ("gate", ("installs, lints, type checks, runs the whole test suite and builds; the number of "
             "tests must grow and every contract item must exist in the code")),
    ("reviewer", ("a second model reviews the diff against the acceptance criteria and the "
                 "standards before anything is merged")),
    ("merge", "merges the task into the target branch and pushes"),
    ("final QA", ("maps every acceptance criterion to the tests that cover it; adds a coverage "
                 "task when one is missing")),
    ("deploy", ("starts the app and clicks through the acceptance criteria in a real headless "
                "browser, with screenshots")),
    ("report", "writes the run report from the recorded numbers"),
)


def _secret_values(data_dir: Path | None) -> list[str]:
    values = {v for k, v in os.environ.items() if _SECRET_NAME.search(k) and len(v) >= 8}
    if data_dir is not None:
        path = Path(data_dir) / "secrets.env"
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                _, _, value = line.partition("=")
                if len(value.strip()) >= 8:
                    values.add(value.strip())
        except OSError:
            pass
    return sorted(values, key=len, reverse=True)


def redact(text: str, secrets: list[str]) -> str:
    for value in secrets:
        text = text.replace(value, REDACTED)
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(REDACTED, text)
    for pattern in _KEEP_PREFIX_PATTERNS:
        text = pattern.sub(lambda m: m.group(1) + REDACTED + (m.group(2) if m.lastindex == 2
                                                              else ""), text)
    return text


def _cut(text, limit: int = MESSAGE_CHARS) -> str:
    text = "" if text is None else str(text)
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n…[{len(text) - limit} characters cut]…\n{text[-half:]}"


def _line(text, limit: int = 300) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _json(ctx: RunContext, name: str):
    try:
        return json.loads(ctx.read_artifact(name))
    except (OSError, ValueError):
        return None


def _bullets(items: list[str], empty: str = "_none_") -> list[str]:
    if not items:
        return [empty, ""]
    shown = items[:LIST_MAX]
    more = [f"- … and {len(items) - LIST_MAX} more (see factory-logs/events.jsonl)"] \
        if len(items) > LIST_MAX else []
    return [f"- {i}" for i in shown] + more + [""]


def _how_it_works(ctx: RunContext) -> list[str]:
    models: dict[str, list[str]] = {}
    for r in ctx.db.query("SELECT agent, model_key, COUNT(*) AS n FROM llm_calls WHERE run_id=? "
                          "AND status='ok' GROUP BY agent, model_key ORDER BY agent, n DESC",
                          (ctx.run_id,)):
        models.setdefault(r["agent"], []).append(f"{r['model_key']} ({r['n']} calls)")
    out = ["## How the factory works", "",
           ("AutoMinds is a pipeline of agents with one job each. Every step is recorded (events, "
            "model calls, commands, test runs) and the factory commits as `AutoMinds Factory`. "
            "It runs only on free or open-weight models through an OpenAI-compatible gateway "
            "that retries and falls back to the next model of a role when one fails."), ""]
    for name, job in STATIONS:
        out.append(f"1. **{name}**: {job}.")
    out += ["", "Models used in this run, per agent:", ""]
    out += _bullets([f"{agent}: {', '.join(m)}" for agent, m in models.items()])
    return out


def _how_it_tested(ctx: RunContext) -> list[str]:
    rid = ctx.run_id
    out = ["## How it tested its own work", ""]
    runs = ctx.db.query("SELECT phase, passed, failed, errors, total FROM test_runs WHERE run_id=? "
                        "AND phase IN ('baseline', 'final') ORDER BY id", (rid,))
    last = {r["phase"]: r for r in runs}
    for phase in ("baseline", "final"):
        r = last.get(phase)
        if r:
            out.append(f"- {phase} test suite: {r['passed']} passed, {r['failed']} failed, "
                       f"{r['errors']} errors of {r['total']}")
    gates = ctx.db.one("SELECT COUNT(*) AS n FROM test_runs WHERE run_id=? AND task_id IS NOT NULL",
                       (rid,))["n"]
    out.append(f"- gate test runs on task branches: {gates} (every change ran the whole suite "
               "before review)")
    tasks = ctx.db.query("SELECT id, title, status, attempts, review_rounds FROM tasks "
                         "WHERE run_id=? ORDER BY id", (rid,))
    merged = sum(1 for t in tasks if t["status"] == "merged")
    out.append(f"- tasks merged: {merged} of {len(tasks)}; review rounds in total: "
               f"{sum(t['review_rounds'] or 0 for t in tasks)}")
    acc = _json(ctx, "acceptance.json")
    if isinstance(acc, dict) and isinstance(acc.get("rows"), list):
        rows = acc["rows"]
        covered = sum(1 for r in rows if r.get("status") == "covered")
        out.append(f"- acceptance criteria covered by tests: {covered} of {len(rows)}")
    browser = _json(ctx, "browser.json")
    if isinstance(browser, dict):
        if browser.get("skipped"):
            out.append(f"- real-browser check skipped: {_line(browser['skipped'])}")
        else:
            finds = browser.get("findings") or []
            counts = {s: sum(1 for f in finds if f.get("status") == s)
                      for s in ("pass", "fail", "unclear")}
            out.append(f"- real-browser check at {browser.get('url')}: "
                       f"{len(browser.get('steps') or [])} steps, criteria {counts['pass']} pass, "
                       f"{counts['fail']} fail, {counts['unclear']} unclear "
                       "(screenshots in factory-logs/browser/)")
    deploy = _json(ctx, "deploy.json")
    if isinstance(deploy, dict):
        out.append(f"- deploy: {deploy.get('method')} healthy={deploy.get('healthy')} "
                   f"{_line(deploy.get('detail'), 160)}")
    return out + [""]


def _decisions(ctx: RunContext) -> list[str]:
    out = ["## Decisions it made, and why", ""]
    spec = _json(ctx, "spec.json")
    assumptions = spec.get("assumptions", []) if isinstance(spec, dict) else []
    out += [("Unclear points in the spec and how they were settled (asked a person when it "
             "blocked the work, otherwise decided on purpose and written down):"), ""]
    out += _bullets([_line(a) for a in assumptions])
    seen: set[str] = set()
    picks = []
    for r in ctx.db.query("SELECT actor, summary FROM events WHERE run_id=? AND type='decision' "
                          "ORDER BY id", (ctx.run_id,)):
        s = r["summary"] or ""
        if s.startswith("ambiguity resolved") or s.lower().startswith(_ROUTINE) or s in seen:
            continue
        seen.add(s)
        picks.append(f"{r['actor']}: {_line(s)}")
    out += ["Other decisions during the run:", ""]
    return out + _bullets(picks)


def _stuck(ctx: RunContext) -> list[str]:
    rid = ctx.run_id
    out = ["## Where it got stuck, and what people did", ""]
    blocked = [f"task {t['id']} {t['status']}: {_line(t['title'], 90)}: "
               f"{_line(t['blocked_reason'], 200)}"
               for t in ctx.db.query("SELECT id, title, status, blocked_reason FROM tasks "
                                     "WHERE run_id=? AND status IN ('blocked', 'skipped') "
                                     "ORDER BY id", (rid,))]
    out += ["Tasks that did not merge:", ""] + _bullets(blocked)
    esc = [_line(r["summary"]) for r in ctx.db.query(
        "SELECT summary FROM events WHERE run_id=? AND type='escalation' ORDER BY id", (rid,))]
    errors: dict[str, int] = {}
    for r in ctx.db.query("SELECT summary FROM events WHERE run_id=? AND type='error'", (rid,)):
        key = _line(r["summary"], 140)
        errors[key] = errors.get(key, 0) + 1
    out += ["Model escalations and errors the factory recovered from:", ""]
    out += _bullets(esc + [f"{n}x {e}" for e, n in sorted(errors.items(), key=lambda x: -x[1])])
    row = ctx.db.one("SELECT human_inputs, external_inputs FROM runs WHERE id=?", (rid,)) or {}
    qs = ctx.db.query("SELECT asked_by, question, status, answer, answered_by FROM human_questions "
                      "WHERE run_id=? ORDER BY id", (rid,))
    out += [f"Human inputs counted: {row.get('human_inputs') or 0}; questions asked: {len(qs)}.",
            ""]
    out += _bullets([f"{q['asked_by']} asked: {_line(q['question'], 200)} → "
                     f"{_line(q['answer'] or '(no answer)', 150)} "
                     f"({q['status']}{', by ' + q['answered_by'] if q['answered_by'] else ''})"
                     for q in qs], empty="_no questions to people_")
    people = [_line(r["summary"]) for r in ctx.db.query(
        "SELECT summary FROM events WHERE run_id=? AND type='decision' AND summary LIKE "
        "'human intervention%' ORDER BY id", (rid,))]
    if people:
        out += ["Interventions by people:", ""] + _bullets(people)
    crs = ctx.db.query("SELECT text, source, status FROM change_requests WHERE run_id=? "
                       "ORDER BY id", (rid,))
    out += ["Change requests (new stories) received during the run:", ""]
    out += _bullets([f"[{c['status']}, from {c['source']}] {_line(c['text'], 240)}" for c in crs])
    return out


def _cost(ctx: RunContext) -> list[str]:
    rid = ctx.run_id
    out = ["## Cost and time", ""]
    rows = ctx.db.query("SELECT model_key, COUNT(*) AS calls, SUM(COALESCE(prompt_tokens,0)) AS p, "
                        "SUM(COALESCE(completion_tokens,0)) AS c, SUM(COALESCE(cost_usd,0)) AS usd "
                        "FROM llm_calls WHERE run_id=? GROUP BY model_key ORDER BY p DESC", (rid,))
    total = sum((r["p"] or 0) + (r["c"] or 0) for r in rows)
    out += _bullets([f"{r['model_key']}: {r['calls']} calls, {r['p']} prompt + {r['c']} completion "
                     f"tokens, ${r['usd'] or 0:.4f}" for r in rows])
    created = (ctx.db.one("SELECT created_at FROM runs WHERE id=?", (rid,)) or {}).get("created_at")
    minutes = ""
    try:
        start = datetime.fromisoformat(created)
        minutes = f"{(datetime.now(UTC) - start).total_seconds() / 60:.0f} min"
    except (TypeError, ValueError):
        pass
    out += [f"Total tokens: {total}. Elapsed since the run started: {minutes or 'unknown'}.", ""]
    return out


def build_factory_md(ctx: RunContext) -> str:
    out = ["# FACTORY.md", "",
           (f"This change was built by the AutoMinds software factory, run `{ctx.run_id}`. Every "
            "commit by `AutoMinds Factory` was written by the factory; no person wrote code or "
            "committed. The full trail (agent logs, the prompts they were given, every command "
            f"and its output, test runs, reviews, screenshots) is in `{LOGS_DIR}/`."), ""]
    for part in (_how_it_works, _how_it_tested, _decisions, _stuck, _cost):
        try:
            out += part(ctx)
        except Exception as exc:  # noqa: BLE001 - one broken section must not lose the rest
            out += [f"_(section unavailable: {type(exc).__name__})_", ""]
    return "\n".join(out).rstrip() + "\n"


def _write(path: Path, text: str, secrets: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(redact(text, secrets), encoding="utf-8")


def _agent_logs(ctx: RunContext, dest: Path, secrets: list[str]) -> None:
    sizes: dict[str, int] = {}
    handles: dict[str, TextIO] = {}
    with ExitStack() as stack:
        for r in ctx.db.query("SELECT * FROM llm_calls WHERE run_id=? ORDER BY id", (ctx.run_id,)):
            agent = re.sub(r"[^a-zA-Z0-9_-]", "_", r.get("agent") or "unknown")
            entry = {k: r.get(k) for k in ("id", "ts_start", "task_id", "model_key", "provider",
                                            "status", "latency_ms", "prompt_tokens",
                                            "completion_tokens", "prompt_name", "error")}
            if sizes.get(agent, 0) < AGENT_LOG_BYTES:
                try:
                    req = json.loads(r.get("request_json") or "{}")
                    entry["messages"] = [{"role": m.get("role"), "content": _cut(m.get("content"))}
                                         for m in (req.get("messages") or [])
                                         if isinstance(m, dict)]
                except (ValueError, AttributeError):
                    entry["request"] = _cut(r.get("request_json"))
                entry["response"] = _cut(r.get("response_json"))
            line = redact(json.dumps(entry, default=str, ensure_ascii=False), secrets) + "\n"
            if agent not in handles:
                (dest / "agents").mkdir(parents=True, exist_ok=True)
                handles[agent] = stack.enter_context(
                    open(dest / "agents" / f"{agent}.jsonl", "w", encoding="utf-8"))
            handles[agent].write(line)
            sizes[agent] = sizes.get(agent, 0) + len(line)


def write_logs(ctx: RunContext, dest: Path, secrets: list[str]) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    run_dir = ctx.art_dir.parent
    _agent_logs(ctx, dest, secrets)
    hands = run_dir / "hands"
    for log in sorted(hands.glob("*.jsonl")) if hands.is_dir() else []:
        _write(dest / "agents" / "coding-agent" / log.name,
               log.read_text(encoding="utf-8", errors="replace"), secrets)
    events = run_dir / "events.jsonl"
    if events.exists():
        _write(dest / "events.jsonl", events.read_text(encoding="utf-8", errors="replace"), secrets)
    cmds = ctx.db.query("SELECT ts, agent, task_id, cmd, exit_code, duration_ms, timed_out, "
                        "output_tail FROM tool_commands WHERE run_id=? ORDER BY id", (ctx.run_id,))
    _write(dest / "tool-commands.jsonl",
           "".join(json.dumps(c, default=str, ensure_ascii=False) + "\n" for c in cmds), secrets)
    for name, text in sorted(all_prompt_texts().items()):
        _write(dest / "prompts" / name, text, secrets)
    if ctx.art_dir.is_dir():
        for art in sorted(ctx.art_dir.iterdir()):
            if art.is_file() and art.suffix in (".md", ".json") \
                    and art.stat().st_size <= ARTIFACT_MAX_BYTES:
                _write(dest / "artifacts" / art.name,
                       art.read_text(encoding="utf-8", errors="replace"), secrets)
        shots = sorted((ctx.art_dir / "browser").glob("*.png")) \
            if (ctx.art_dir / "browser").is_dir() else []
        for shot in shots[:SCREENSHOTS_MAX]:
            (dest / "browser").mkdir(parents=True, exist_ok=True)
            shutil.copy2(shot, dest / "browser" / shot.name)
    _write(dest / "README.md", "\n".join([
        "# factory-logs", "",
        f"The trail of AutoMinds run `{ctx.run_id}` (see ../FACTORY.md).", "",
        ("- `agents/<agent>.jsonl`: every model call of that agent: model, tokens, latency, the "
         "messages it was sent (the prompts) and its reply"),
        "- `agents/coding-agent/`: the coding agent's own step logs, one file per task attempt",
        "- `prompts/`: the prompt templates every agent was given",
        "- `tool-commands.jsonl`: every command the factory ran, its exit code and output tail",
        "- `events.jsonl`: the run's full event log (stations, decisions, reviews, merges, pushes)",
        "- `artifacts/`: spec, plan, contract, gate results, reviews, acceptance map, report",
        "- `browser/`: screenshots of the real-browser check", "",
        "Secrets (API keys, tokens) are replaced by `[redacted]`.", ""]), secrets)


def hand_in(ctx: RunContext, target: str) -> str | None:
    """Write FACTORY.md and factory-logs/ on `target` and commit them as the factory. Returns the
    commit sha, or None when nothing changed. The caller pushes."""
    secrets = _secret_values(ctx.cfg.factory.data_dir)
    ctx.git.reset_hard()
    ctx.git.checkout(target)
    write_logs(ctx, ctx.workdir / LOGS_DIR, secrets)
    report = ctx.art_dir / "REPORT.md"
    if report.exists():
        _write(ctx.workdir / LOGS_DIR / "REPORT.md", report.read_text(encoding="utf-8"), secrets)
    _write(ctx.workdir / FACTORY_MD, build_factory_md(ctx), secrets)
    return ctx.git.commit_paths(
        [FACTORY_MD, LOGS_DIR],
        f"docs(factory): FACTORY.md and factory-logs for run {ctx.run_id}")
