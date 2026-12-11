"""Final QA: run the full suite on the target branch and map each acceptance criterion to tests."""
from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field

from autominds.artifacts import Spec
from autominds.db import now_iso
from autominds.events import EventType
from autominds.prompts import render
from autominds.stations.base import RunContext
from autominds.workspace.detect import Commands
from autominds.workspace.testdiff import is_test_file
from autominds.workspace.testparse import TestResult, clear_reports, parse_test_output

AGENT = "qa"
MAX_FILE_BYTES = 300_000
MAX_NAMES = 800
NAME_PATTERNS = (
    re.compile(r"def (test_\w+)"),
    re.compile(r"func (Test\w+)"),
    re.compile(r"(?<![\w.])(?:it|test)\(\s*['\"`](.+?)['\"`]"),
    re.compile(r"@Test\s+(?:public\s+)?void\s+(\w+)"),
)


class AcceptanceRow(BaseModel):
    ac: str
    covered_by: list[str]
    status: Literal["covered", "uncovered"]


class Acceptance(BaseModel):
    rows: list[AcceptanceRow]
    full_suite: TestResult
    mapped: bool = True  # False when the LLM mapping failed; nothing is known about coverage


class QARow(BaseModel):
    ac: str
    covered_by: list[str] = Field(default_factory=list)


class QAMapping(BaseModel):
    rows: list[QARow]


def list_tests(ctx: RunContext) -> list[str]:
    """`path::name` for every test found in the tracked test files of the checkout."""
    res = ctx.shell.run(ctx.run_id, AGENT, "git ls-files", ctx.workdir,
                        cancellable=False)  # read-only: an abort never turns it into data
    found: list[str] = []
    for path in sorted(p for p in res.output.splitlines() if p and is_test_file(p)):
        file = ctx.workdir / path
        try:
            if file.stat().st_size > MAX_FILE_BYTES:
                continue
            text = file.read_text(errors="replace")
        except OSError:
            continue
        for pat in NAME_PATTERNS:
            found += [f"{path}::{n}" for n in pat.findall(text)]
    return list(dict.fromkeys(found))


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


def _run(ctx, spec: Spec, commands: Commands, target: str) -> Acceptance:
    ctx.git.reset_hard()
    ctx.git.checkout(target)
    suite = _full_suite(ctx, commands)
    acs = spec.active_acs()
    names = list_tests(ctx)[:MAX_NAMES]
    valid = set(names)
    mapped, by_ac = True, {}
    try:
        prompt = render("qa", acs=acs, tests=names, schema=json.dumps(QAMapping.model_json_schema()))
        mapping = ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                               schema=QAMapping, prompt_name="qa")
        for row in mapping.rows:
            by_ac.setdefault(row.ac, [])
            by_ac[row.ac] += [n for n in row.covered_by if n in valid and n not in by_ac[row.ac]]
    except Exception as exc:  # noqa: BLE001 - an unmappable suite must not fail the finished run
        mapped, by_ac = False, {}
        ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT,
                     f"final QA could not map acceptance criteria: {exc}",
                     error=f"{type(exc).__name__}: {exc}")
    rows = [AcceptanceRow(ac=a.id, covered_by=by_ac.get(a.id, []),
                          status="covered" if by_ac.get(a.id) else "uncovered") for a in acs]
    result = Acceptance(rows=rows, full_suite=suite, mapped=mapped)
    ctx.write_artifact("acceptance.json", result)
    return result
