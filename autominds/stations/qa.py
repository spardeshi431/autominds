"""Final QA: run the full suite on the target branch and map each acceptance criterion to tests."""
from __future__ import annotations

import json
import re
import shlex
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, Field

from autominds.artifacts import Spec
from autominds.db import now_iso
from autominds.events import EventType
from autominds.prompts import render
from autominds.stations.base import RunContext
from autominds.workspace.detect import Commands
from autominds.workspace.testdiff import is_test_file
from autominds.workspace.testparse import (
    GO_PACKAGE_FAILED,
    TestResult,
    clear_reports,
    parse_test_output,
)

AGENT = "qa"
QA_RESULT = "qa.result"  # event: the compact final-QA summary metrics read
MAX_FILE_BYTES = 300_000
MAX_NAMES = 800
SNIPPET_LINES = 25
SNIPPET_CHARS = 600
SNIPPETS_TOTAL = 6000
PROBLEM_CHARS = 4000
NAME_PATTERNS = (
    re.compile(r"def (test_\w+)"),
    re.compile(r"func (Test\w+)"),
    re.compile(r"(?<![\w.])(?:it|test)\(\s*['\"`](.+?)['\"`]"),
    re.compile(r"@Test\s+(?:public\s+)?void\s+(\w+)"),
)
_PATH_TOKEN = re.compile(r"(?:[\w.-]+/)*[\w-]+\.[A-Za-z][A-Za-z0-9]{0,7}\b|[\w.-]+/[\w./-]*\w")
SMOKE_VERIFY = ("http_probe", "cli")  # may be verified by the smoke run instead of a test
# a requirement's `verify` (spec) -> how final QA checks its ACs; the first kind present wins
VERIFY_KIND = {"unit_test": "test", "integration_test": "test", "test": "test",
               "http_probe": "http_probe", "http": "http_probe", "cli_run": "cli", "cli": "cli",
               "file_check": "file_check", "manual": "manual"}
VERIFY_ORDER = ("test", "http_probe", "cli", "file_check", "manual")

Status = Literal["covered", "failing", "unverified", "uncovered"]


class AcceptanceRow(BaseModel):
    """`covered`: a mapped test passed in the final suite (or the file of a file_check AC is
    there); `failing`: a mapped test failed; `unverified`: mapped but the result is unknown, a
    manual AC, or an http_probe/cli AC left to the smoke run; `uncovered`: no test verifies it."""
    ac: str
    covered_by: list[str]
    status: Status
    verify: str = ""
    note: str = ""


class Acceptance(BaseModel):
    rows: list[AcceptanceRow]
    full_suite: TestResult
    mapped: bool = True  # False when the LLM mapping failed; nothing is known about coverage
    gaps: list[str] = Field(default_factory=list)  # asks of the problem no AC covers


class QARow(BaseModel):
    ac: str
    covered_by: list[str] = Field(default_factory=list)


class QAMapping(BaseModel):
    rows: list[QARow]
    gaps: list[str] = Field(
        default_factory=list,
        description="Explicit asks of the original problem statement that no acceptance "
                    "criterion covers, one short sentence each; empty when every ask is covered.")


def _test_files(ctx: RunContext) -> list[str]:
    res = ctx.shell.run(ctx.run_id, AGENT, "git ls-files", ctx.workdir)
    return sorted(p for p in res.output.splitlines() if p and is_test_file(p))


def _read(ctx: RunContext, path: str) -> str | None:
    file = ctx.workdir / path
    try:
        if file.stat().st_size > MAX_FILE_BYTES:
            return None
        return file.read_text(errors="replace")
    except OSError:
        return None


def list_tests(ctx: RunContext) -> list[str]:
    """`path::name` for every test found in the tracked test files of the checkout."""
    found: list[str] = []
    for path in _test_files(ctx):
        text = _read(ctx, path)
        if text is None:
            continue
        for pat in NAME_PATTERNS:
            found += [f"{path}::{n}" for n in pat.findall(text)]
    return list(dict.fromkeys(found))


def _snippet(text: str, name: str) -> str:
    """The test's opening lines: from its definition to the next test or a line cap."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if name in line and any(p.search(line) for p in NAME_PATTERNS):
            body = [line]
            for nxt in lines[i + 1:i + SNIPPET_LINES]:
                if any(p.search(nxt) for p in NAME_PATTERNS):
                    break
                body.append(nxt)
            return "\n".join(body).rstrip()[:SNIPPET_CHARS]
    return ""


def snippets_for(ctx: RunContext, names: list[str], first: set[str] = frozenset()) -> dict[str, str]:
    """Short bodies of the tests, files in `first` (changed by the run) first, capped in total."""
    texts: dict[str, str | None] = {}
    out: dict[str, str] = {}
    total = 0
    ordered = sorted(names, key=lambda n: n.split("::", 1)[0] not in first)
    for name in ordered:
        path, _, short = name.partition("::")
        if path not in texts:
            texts[path] = _read(ctx, path)
        snip = _snippet(texts[path] or "", short)
        if not snip:
            continue
        if total + len(snip) > SNIPPETS_TOTAL:
            break
        out[name] = snip
        total += len(snip)
    return out


def _changed_files(ctx: RunContext) -> set[str]:
    """Files the run changed: from the first task's start to the checked-out target."""
    row = ctx.db.one("SELECT base_sha FROM tasks WHERE run_id=? AND base_sha IS NOT NULL "
                     "ORDER BY id LIMIT 1", (ctx.run_id,))
    if not row:
        return set()
    res = ctx.shell.run(ctx.run_id, AGENT, f"git diff --name-only {shlex.quote(row['base_sha'])} HEAD",
                        ctx.workdir)
    return set(res.output.splitlines()) if res.exit_code == 0 else set()


def _short(test_id: str) -> str:
    """A test's own name from any id form: `path::Class::name[param]`, `TestX/sub`."""
    return test_id.split("[", 1)[0].rsplit("::", 1)[-1].split("/", 1)[0].strip()


def outcome_of(name: str, suite: TestResult) -> Literal["passed", "failed", "unknown"]:
    """What the final suite says about one mapped test (`path::name`). Matched by name only, so a
    same-named failing test elsewhere counts as a failure: never a false pass."""
    path, _, short = name.rpartition("::")
    for f in suite.failing:
        if f.endswith(GO_PACKAGE_FAILED):  # its tests never ran
            pkg, folder = f.removesuffix(GO_PACKAGE_FAILED), str(PurePosixPath(path).parent)
            if folder != "." and (pkg == folder or pkg.endswith("/" + folder)):
                return "failed"
        elif _short(f) == _short(short or name):
            return "failed"
    if suite.parsed_from == "exit_code":
        return "passed" if suite.exit_code == 0 else "unknown"
    if suite.total == 0 or suite.failed + suite.errors > len(suite.failing):
        return "unknown"  # failures the parser could not name may include this test
    return "passed"


def _file_present(ctx: RunContext, text: str) -> bool:
    """A file_check AC: some path it names exists in the shipped checkout."""
    paths = [t.removeprefix("./") for t in _PATH_TOKEN.findall(text)]
    return any((ctx.workdir / p).exists() for p in paths if p and ".." not in p)


def ac_verify(spec: Spec, ac) -> str:
    """How an AC is verified: its own `verify`, else that of the requirements delivering it
    (strictest first); "" when the spec does not say (plain test mapping)."""
    kinds = {VERIFY_KIND.get(str(getattr(ac, "verify", "") or "").lower(), "")}
    kinds |= {VERIFY_KIND.get(str(getattr(r, "verify", "") or "").lower(), "")
              for r in getattr(spec, "requirements", []) if ac.id in (getattr(r, "ac", []) or [])}
    return next((k for k in VERIFY_ORDER if k in kinds), "")


def _row(ctx: RunContext, ac, tests: list[str], suite: TestResult,
         verify: str = "") -> AcceptanceRow:
    outcomes = [outcome_of(t, suite) for t in tests]

    def row(status: str, note: str = "") -> AcceptanceRow:
        return AcceptanceRow(ac=ac.id, covered_by=tests, status=status, verify=verify, note=note)

    if verify == "manual":
        return row("unverified", "manual check")
    if "failed" in outcomes:
        failed = [t for t, o in zip(tests, outcomes) if o == "failed"]
        return row("failing", "failing: " + ", ".join(failed))
    if outcomes and all(o == "passed" for o in outcomes):
        return row("covered")
    if outcomes:
        return row("unverified", "the final suite did not report these tests' results")
    if verify == "file_check" and _file_present(ctx, ac.text):
        return row("covered", "file present")
    if verify in SMOKE_VERIFY:
        return row("unverified", "left to the smoke run")
    return row("uncovered")


def run_final_qa(ctx: RunContext, spec: Spec, commands: Commands, target_branch: str) -> Acceptance:
    ctx.agent(AGENT, "working", "final QA")
    try:
        return _run(ctx, spec, commands, target_branch)
    finally:
        ctx.agent(AGENT, "idle")


def _full_suite(ctx: RunContext, commands: Commands) -> TestResult:
    if not commands.test:
        return TestResult(passed=0, failed=0, errors=0, skipped=0, total=0, failing=[],
                          parsed_from="exit_code", exit_code=1)
    clear_reports(ctx.workdir, commands.test_report)
    res = ctx.shell.run(ctx.run_id, AGENT, commands.test, ctx.workdir,
                        timeout_s=ctx.cfg.factory.limits.command_timeout_s,
                        env={"PYTHONDONTWRITEBYTECODE": "1"})
    tests = parse_test_output(res.output, res.exit_code, repo=ctx.workdir,
                              report_glob=commands.test_report)
    ctx.db.insert("test_runs", run_id=ctx.run_id, task_id=None, phase="final",
                  passed=tests.passed, failed=tests.failed, errors=tests.errors,
                  skipped=tests.skipped, total=tests.total, failing_json=json.dumps(tests.failing),
                  parsed_from=tests.parsed_from, ts=now_iso())
    return tests


def _problem(ctx: RunContext) -> str:
    row = ctx.db.one("SELECT problem FROM runs WHERE id=?", (ctx.run_id,))
    text = (row or {}).get("problem") or ""
    return text[:PROBLEM_CHARS] + ("\n…[truncated]" if len(text) > PROBLEM_CHARS else "")


def _run(ctx, spec: Spec, commands: Commands, target: str) -> Acceptance:
    ctx.git.reset_hard()
    ctx.git.checkout(target)
    suite = _full_suite(ctx, commands)
    acs = spec.active_acs()
    names = list_tests(ctx)[:MAX_NAMES]
    valid = set(names)
    mapped, by_ac, gaps = True, {}, []
    try:
        snippets = snippets_for(ctx, names, _changed_files(ctx))
        prompt = render("qa", acs=acs, tests=names, snippets=snippets, problem=_problem(ctx),
                        schema=json.dumps(QAMapping.model_json_schema()))
        mapping = ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                               schema=QAMapping, prompt_name="qa")
        for row in mapping.rows:
            by_ac.setdefault(row.ac, [])
            by_ac[row.ac] += [n for n in row.covered_by if n in valid and n not in by_ac[row.ac]]
        gaps = [g.strip() for g in mapping.gaps if g and g.strip()]
    except Exception as exc:  # noqa: BLE001 - an unmappable suite must not fail the finished run
        mapped, by_ac = False, {}
        ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                     f"final QA could not map acceptance criteria: {exc}",
                     error=f"{type(exc).__name__}: {exc}")
    rows = [_row(ctx, a, by_ac.get(a.id, []), suite, ac_verify(spec, a)) for a in acs]
    result = Acceptance(rows=rows, full_suite=suite, mapped=mapped, gaps=gaps)
    ctx.write_artifact("acceptance.json", result)
    _emit_result(ctx, result, {a.id: a.text for a in acs})
    return result


def _emit_result(ctx: RunContext, result: Acceptance, texts: dict[str, str]) -> None:
    """The compact summary metrics read (they never read artifacts): one `qa.result` event."""
    counts: dict[str, int] = {}
    for r in result.rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    suite = result.full_suite
    ctx.bus.emit(
        ctx.run_id, QA_RESULT, AGENT,
        f"final QA: {counts.get('covered', 0)}/{len(result.rows)} acceptance criteria verified"
        + (f", {len(result.gaps)} gap(s)" if result.gaps else ""),
        station=ctx.station, mapped=result.mapped, gaps=result.gaps,
        rows=[{"ac": r.ac, "status": r.status, "verify": r.verify, "note": r.note,
               "text": texts.get(r.ac, "")[:300]} for r in result.rows],
        suite={"passed": suite.passed, "failed": suite.failed, "errors": suite.errors,
               "total": suite.total, "exit_code": suite.exit_code,
               "parsed_from": suite.parsed_from, "failing": suite.failing[:20]})
