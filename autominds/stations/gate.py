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
from autominds.workspace.shell import CmdResult, CommandDenied
from autominds.stations.base import RunContext
from autominds.stations.scout import MANIFESTS
from autominds.workspace.detect import Commands
from autominds.workspace.git import SCRATCH_EXCLUDES, Git
from autominds.workspace.testdiff import TestChanges, analyze_test_changes, check_contract
from autominds.workspace.testparse import (TestResult, clear_reports, parse_test_output,
                                           readable_output)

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
CHECK_OUTPUT_TAIL = 3000  # a failed build, type check or database setup: what the developer sees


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
    typecheck_ok: bool | None = None


def _generated(path: str) -> bool:
    """A file a tool writes whole, not reviewed code: drizzle-kit's migration snapshot and journal
    (a snapshot is the full schema, thousands of lines for any schema change)."""
    p = PurePosixPath(path)
    return p.parent.name == "meta" and (p.name.endswith("_snapshot.json") or p.name == "_journal.json")


def _scan_diff(diff: str, github_token: str | None = None) -> tuple[int, list[str]]:
    """Returns (added+removed lines excluding lock and generated files, secret findings in added
    lines).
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
            if PurePosixPath(path).name not in LOCK_FILES and not _generated(path):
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
        if row["status"] in ("merged", "reviewed"):
            merged |= items
        elif row["blocked_reason"] != "dropped by replan":
            open_ |= items
    return merged - open_


def _describe(item: ContractItem) -> str:
    text = f"{item.id} [{item.kind}] {item.value}"
    # a file item is checked by path: say so, or "README" looks satisfied by an existing README.md
    return text + " (no file at exactly this path)" if item.kind == "file" else text


def run_gate(ctx: RunContext, task: PlanTask, spec: Spec, commands: Commands, base_ref: str,
             before: TestResult | None, baseline: TestResult | None) -> GateResult:
    ctx.agent(AGENT, "working", "gate checks", task.id)
    try:
        return _run(ctx, task, spec, commands, base_ref, before, baseline)
    finally:
        ctx.agent(AGENT, "idle", "", task.id)


def _skips_that_ran(tests: TestResult | None, before: TestResult | None) -> int | None:
    """Tests skipped in this run beyond those skipped before the task; None when the runner can't say."""
    if tests is None or tests.parsed_from == "exit_code":
        return None
    return max(tests.skipped - (before.skipped if before else 0), 0)


def _skip_reason(added: list[str], ran: int | None) -> str:
    if ran is None:
        happened = "the test output does not show whether they ran"
    else:
        happened = f"{ran} test{' was' if ran == 1 else 's were'} skipped when the tests ran"
    return (f"tests skipped: {happened}; skip calls added: {', '.join(added)}. "
            "Remove the skip calls you added: the factory does not accept skipped tests. "
            "If something a test needs is missing, let the test fail instead.")


def _run(ctx, task, spec, commands, base_ref, before, baseline) -> GateResult:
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

    logs: list[str] = []  # outputs of the failed checks, for the developer

    def check(cmd: str | None, what: str) -> bool | None:
        """Run one must-pass check; None when there is none or it was denied."""
        if not cmd:
            return None
        res = sh(cmd, what)
        if res is None:
            reasons.append(f"command denied: {what}")
            return None
        if res.exit_code != 0:
            reasons.append(f"the {what} failed")
            logs.append(f"{what.capitalize()} output (tail):\n"
                        + readable_output(res.output)[-CHECK_OUTPUT_TAIL:])
        return res.exit_code == 0

    build_ok = check(commands.build, "build")
    typecheck_ok = check(commands.typecheck, "type check")
    lint_res = sh(commands.lint, "lint") if commands.lint else None
    lint_ok = None if lint_res is None else lint_res.exit_code == 0

    tests: TestResult | None = None
    output, new_failures, tests_added = "", [], 0
    if not commands.test:
        reasons.append("there is no test command")
    else:
        check(commands.setup, "database setup")  # a new migration must be applied before the tests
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
        ran = _skips_that_ran(tests, before)
        if ran != 0:  # a guarded skip that did not fire here let every test run: trust the run
            reasons.append(_skip_reason(changes.skipped_added, ran))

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

    diff_lines, secrets = _scan_diff(git.diff(base_ref, None), _stored_github_token(ctx))
    # an empty diff whose contract is all present with green tests: earlier tasks already built and
    # tested this one, so there is nothing to add (without contract evidence, tests are still due)
    already_done = (diff_lines == 0 and bool(wanted) and not contract_missing
                    and tests is not None and tests.exit_code == 0
                    and tests.failed + tests.errors == 0 and not tests.failing)
    if tests is not None and tests_added <= 0 and task.kind in TESTS_REQUIRED_KINDS and not already_done:
        reasons.append("no new tests were added")

    if diff_lines > limits.max_diff_lines:
        reasons.append(f"diff too large: {diff_lines} lines > {limits.max_diff_lines}")
    if secrets:
        reasons.append(f"secrets found: {', '.join(secrets)}")

    failure_text = "\n".join(reasons)
    if logs:
        failure_text += "\n\n" + "\n\n".join(logs)
    if tests is not None and tests.failing:
        failure_text += "\n\nFailing tests:\n" + "\n".join(tests.failing[:FAILING_SHOWN])
    tests_ok = (tests is not None and tests.exit_code == 0 and not tests.failing
                and tests.failed + tests.errors == 0)
    # a log of passing tests reads as "all good" and buries the real reason, so only show a failing one
    if output and not tests_ok:
        failure_text += "\n\nTest output (tail):\n" + readable_output(output)[-OUTPUT_TAIL:]

    result = GateResult(
        passed=not reasons, reasons=reasons, tests=tests, new_failures=new_failures,
        tests_added=tests_added, test_changes=changes, contract_missing=contract_missing,
        diff_lines=diff_lines, secrets=secrets, lint_ok=lint_ok, build_ok=build_ok,
        typecheck_ok=typecheck_ok, failure_text=failure_text,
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
