"""Gate: deterministic checkpoint (build/lint/test, baseline compare, test-change rule, contract, size, secrets)."""
from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

from pydantic import BaseModel, Field

from autominds.artifacts import ContractItem, PlanTask, Spec
from autominds.db import now_iso
from autominds.events import EventType
from autominds.github.connection import load_token
from autominds.github.git_auth import GITHUB_TOKEN_RE
from autominds.metrics import DONE
from autominds.workspace.shell import CmdResult, CommandDenied
from autominds.stations.base import RunContext
from autominds.stations.scout import MANIFESTS
from autominds.workspace.detect import Commands
from autominds.workspace.git import SCRATCH_EXCLUDES, Git
from autominds.workspace.testdiff import TestChanges, analyze_test_changes, check_contract
from autominds.workspace.testparse import (GO_PACKAGE_FAILED, TestResult, clear_reports,
                                           parse_test_output)

# a same-size rewrite within one second must never run a stale .pyc
NO_BYTECODE = {"PYTHONDONTWRITEBYTECODE": "1"}
AGENT = "gate"
LOCK_FILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock",
              "Pipfile.lock", "go.sum", "Cargo.lock"}
TESTS_REQUIRED_KINDS = {"feature", "fix", "test", "scaffold"}
GITHUB_TOKEN = "GitHub token"
SECRET_PATTERNS = {
    "AWS access key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "private key": re.compile(r"-----BEGIN (RSA|EC|OPENSSH) PRIVATE KEY-----"),
    "API secret key": re.compile(r"sk-[A-Za-z0-9]{32,}"),
    GITHUB_TOKEN: GITHUB_TOKEN_RE,
}
OUTPUT_TAIL = 6000
FAILING_SHOWN = 20
LINT_OUTPUT_TAIL = 3000
LINT_BASELINE_EVENT = "gate.lint_baseline"


class GateResult(BaseModel):
    passed: bool
    reasons: list[str]
    tests: TestResult | None
    new_failures: list[str]
    tests_added: int
    test_changes: TestChanges
    contract_missing: list[str]
    diff_lines: int
    secrets: list[str]
    lint_ok: bool | None
    build_ok: bool | None
    failure_text: str = Field(default="")
    lint_output: str = ""


def _scan_diff(diff: str, github_token: str | None = None) -> tuple[int, list[str]]:
    """Returns (added+removed lines excluding lock files, secret findings in added lines).
    `github_token`: the connected account's token, found by exact match whatever its shape and
    reported only as a GitHub token."""
    checks = [(name, pat.search) for name, pat in SECRET_PATTERNS.items()]
    if github_token:
        checks.append((GITHUB_TOKEN, lambda text: github_token in text))
    lines, secrets, path, seen = 0, [], "", set()
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path = line.rsplit(" b/", 1)[-1]
        elif line.startswith(("+++", "---")):
            continue
        elif line[:1] in "+-" and line:
            if PurePosixPath(path).name not in LOCK_FILES:
                lines += 1
            if line[0] == "+":
                for name, found in checks:
                    if (path, name) not in seen and found(line):
                        seen.add((path, name))
                        secrets.append(f"{path}: {name}")
    return lines, secrets


def _stored_github_token(ctx: RunContext) -> str | None:
    """The connected GitHub token, if any (never printed); unreadable counts as none."""
    try:
        return load_token(ctx.cfg.factory.data_dir)
    except (OSError, ValueError):
        return None


def _merged_contract_items(ctx: RunContext, task: PlanTask) -> set[str]:
    """Contract item ids delivered by merged (review mode: reviewed, so on the stacked branch)
    tasks and not owned by any task still to do (a change request may have changed them; their
    follow-up task checks them)."""
    merged, open_ = set(), set()
    for row in ctx.db.query("SELECT id, status, blocked_reason, spec_json FROM tasks "
                            "WHERE run_id=?", (ctx.run_id,)):
        if row["id"] == task.id or not row["spec_json"]:
            continue
        try:
            items = set(json.loads(row["spec_json"]).get("contract_items") or [])
        except ValueError:
            continue
        if row["status"] in DONE:
            merged |= items
        elif row["blocked_reason"] != "dropped by replan":
            open_ |= items
    return merged - open_


def _describe(item: ContractItem) -> str:
    return f"{item.id} [{item.kind}] {item.value}"


def lint_baseline(ctx: RunContext, commands: Commands, sha: str | None, task_id: int | None = None,
                  run: bool = False) -> bool | None:
    """Did the lint command pass on commit `sha` (the task's start)? Cached per sha in a
    `gate.lint_baseline` event. With `run` (the checkout is clean at `sha`) an unknown sha is
    linted now; otherwise unknown is None."""
    if not commands.lint or not sha:
        return None
    for row in ctx.db.query("SELECT payload_json FROM events WHERE run_id=? AND type=? "
                            "ORDER BY id DESC", (ctx.run_id, LINT_BASELINE_EVENT)):
        data = json.loads(row["payload_json"] or "{}")
        if data.get("sha") == sha and data.get("lint") == commands.lint:
            return data.get("ok")
    if not run:
        return None
    try:
        res = ctx.shell.run(ctx.run_id, AGENT, commands.lint, ctx.workdir, task_id=task_id,
                            timeout_s=ctx.cfg.factory.limits.command_timeout_s, env=NO_BYTECODE)
    except CommandDenied:
        return None
    ok = res.exit_code == 0 and not res.timed_out
    ctx.bus.emit(ctx.run_id, LINT_BASELINE_EVENT, AGENT,
                 f"lint baseline at {sha[:8]}: {'ok' if ok else 'failing'}", task_id=task_id,
                 sha=sha, lint=commands.lint, ok=ok)
    return ok


def run_gate(ctx: RunContext, task: PlanTask, spec: Spec, commands: Commands, base_ref: str,
             before: TestResult | None, baseline: TestResult | None,
             baseline_lint_ok: bool | None = None) -> GateResult:
    """`baseline_lint_ok`: whether lint passed where the task started (None: unknown); a lint
    failure fails the gate only when it did."""
    ctx.agent(AGENT, "working", "gate checks", task.id)
    try:
        return _run(ctx, task, spec, commands, base_ref, before, baseline, baseline_lint_ok)
    finally:
        ctx.agent(AGENT, "idle", "", task.id)


def _run(ctx, task, spec, commands, base_ref, before, baseline, baseline_lint_ok) -> GateResult:
    limits = ctx.cfg.factory.limits
    git = Git(ctx.shell, ctx.run_id, ctx.workdir, agent=AGENT)
    git.exclude(SCRATCH_EXCLUDES)
    git.stage_all()  # hands never commit; the gate judges the staged working tree

    def sh(cmd: str, which: str) -> CmdResult | None:
        """None means the command was denied by the shell deny-list."""
        try:
            return ctx.shell.run(ctx.run_id, AGENT, cmd, ctx.workdir, task_id=task.id,
                                 timeout_s=limits.command_timeout_s, env=NO_BYTECODE)
        except CommandDenied:
            return None

    reasons: list[str] = []
    changed = git.changed_files(base_ref, None)
    touched = {PurePosixPath(p).name for c in changed for p in (c.path, c.old_path or c.path)}
    if commands.install and touched & (set(MANIFESTS) | LOCK_FILES):
        if sh(commands.install, "install") is None:
            ctx.bus.emit(ctx.run_id, EventType.ERROR, AGENT, "install command denied",
                         task_id=task.id, command="install")

    build_ok = None
    if commands.build:
        res = sh(commands.build, "build")
        if res is None:
            reasons.append("command denied: build")
        else:
            build_ok = res.exit_code == 0
            if not build_ok:
                reasons.append("the build failed")
    lint_res = sh(commands.lint, "lint") if commands.lint else None
    lint_ok = None if lint_res is None else lint_res.exit_code == 0
    if lint_ok is False and baseline_lint_ok is True:
        reasons.append("lint failed (it passed before this change)")

    tests: TestResult | None = None
    output, new_failures, tests_added = "", [], 0
    if not commands.test:
        reasons.append("there is no test command")
    else:
        clear_reports(ctx.workdir, commands.test_report)
        res = sh(commands.test, "test")
        if res is None:
            reasons.append("command denied: test")
        elif res.timed_out:
            output = res.output
            reasons.append("test command timed out")
        else:
            output = res.output
            tests = parse_test_output(output, res.exit_code, repo=ctx.workdir,
                                      report_glob=commands.test_report)
            base_failing = baseline.failing if baseline else []
            new_failures = [t for t in tests.failing if t not in set(base_failing)]
            tests_added = tests.total - (before.total if before else 0)
            if new_failures:
                reasons.append(f"new test failures: {len(new_failures)}")
            broken = [f.removesuffix(GO_PACKAGE_FAILED) for f in new_failures
                      if f.endswith(GO_PACKAGE_FAILED)]
            if broken:  # its tests never ran: a non-zero baseline exit code does not excuse it
                reasons.append("packages failed to build or set up: " + ", ".join(broken))
            nfail = tests.failed + tests.errors
            base_nfail = (baseline.failed + baseline.errors) if baseline else 0
            if tests.parsed_from == "exit_code" and tests.exit_code != 0:
                reasons.append("tests failed but the failing list is unknown")
            elif nfail > 0 and not tests.failing and nfail > base_nfail:
                reasons.append(f"tests failed: {nfail} failing (baseline {base_nfail}), ids unknown")
            elif (tests.exit_code != 0 and nfail == 0
                  and (baseline is None or baseline.exit_code == 0)):
                reasons.append(f"test command exited {tests.exit_code} with no failing tests reported")

    changes = analyze_test_changes(git, base_ref)
    if changes.deleted:
        reasons.append(f"test files deleted: {', '.join(changes.deleted)}")
    if changes.removed_defs:
        reasons.append("tests removed: " + ", ".join(f"{p} (-{n})" for p, n in changes.removed_defs.items()))
    if changes.skipped_added:
        reasons.append("tests skipped: " + ", ".join(changes.skipped_added))

    wanted = set(task.contract_items)
    earlier = _merged_contract_items(ctx, task) - wanted
    contract_errors: list[str] = []
    contract_missing = check_contract(ctx.workdir, [c for c in spec.contract if c.id in wanted],
                                      shell=ctx.shell, run_id=ctx.run_id, task_id=task.id,
                                      errors=contract_errors)
    broken = check_contract(ctx.workdir, [c for c in spec.contract if c.id in earlier],
                            shell=ctx.shell, run_id=ctx.run_id, task_id=task.id,
                            errors=contract_errors)
    by_id = {c.id: c for c in spec.contract}
    reasons += [f"contract check error: {i}" for i in contract_errors]
    if contract_missing:
        reasons.append("contract items missing: " + "; ".join(
            _describe(by_id[i]) for i in contract_missing))
    if broken:  # a later task must not silently break what an earlier one delivered
        reasons.append("contract items of merged tasks missing: " + "; ".join(
            _describe(by_id[i]) for i in broken))
    contract_missing = contract_missing + broken

    if tests is not None and tests_added <= 0 and task.kind in TESTS_REQUIRED_KINDS:
        reasons.append("no new tests were added")

    diff_lines, secrets = _scan_diff(git.diff(base_ref, None), _stored_github_token(ctx))
    if diff_lines > limits.max_diff_lines:
        reasons.append(f"diff too large: {diff_lines} lines > {limits.max_diff_lines}")
    if secrets:
        reasons.append(f"secrets found: {', '.join(secrets)}")

    failure_text = "\n".join(reasons)
    if tests is not None and tests.failing:
        failure_text += "\n\nFailing tests:\n" + "\n".join(tests.failing[:FAILING_SHOWN])
    if output:
        failure_text += "\n\nTest output (tail):\n" + output[-OUTPUT_TAIL:]
    if lint_ok is False and baseline_lint_ok is True and lint_res is not None:
        failure_text += "\n\nLint output (tail):\n" + lint_res.output[-LINT_OUTPUT_TAIL:]

    result = GateResult(
        passed=not reasons, reasons=reasons, tests=tests, new_failures=new_failures,
        tests_added=tests_added, test_changes=changes, contract_missing=contract_missing,
        diff_lines=diff_lines, secrets=secrets, lint_ok=lint_ok, build_ok=build_ok,
        failure_text=failure_text,
        lint_output=lint_res.output[-LINT_OUTPUT_TAIL:] if lint_res else "")
    if tests is not None:
        ctx.db.insert("test_runs", run_id=ctx.run_id, task_id=task.id, phase="gate",
                      passed=tests.passed, failed=tests.failed, errors=tests.errors,
                      skipped=tests.skipped, total=tests.total,
                      failing_json=json.dumps(tests.failing),
                      parsed_from=tests.parsed_from, ts=now_iso())
    ctx.write_artifact(f"gate_{task.id}.json", result)
    ctx.bus.emit(ctx.run_id, EventType.GATE_RESULT, AGENT,
                 f"gate {'passed' if result.passed else 'failed'}: task {task.id}",
                 task_id=task.id, passed=result.passed, reasons=reasons)
    return result
