"""Test-result parsing: JUnit XML first, then per-tool summary regexes, then exit code.

Pure module: inspects strings and report files only.
"""

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Literal

from pydantic import BaseModel


class TestResult(BaseModel):
    __test__ = False  # not a pytest class

    passed: int
    failed: int
    errors: int
    skipped: int
    total: int
    failing: list[str]
    parsed_from: Literal["junit", "pytest", "jest", "vitest", "mocha", "go", "unittest",
                         "exit_code"]
    exit_code: int


def _result(passed, failed, errors, skipped, failing, source, exit_code) -> TestResult:
    return TestResult(
        passed=passed, failed=failed, errors=errors, skipped=skipped,
        total=passed + failed + errors + skipped, failing=failing,
        parsed_from=source, exit_code=exit_code,
    )


def safe_report_glob(report_glob: str | None) -> str | None:
    """The glob if it stays inside the repo; None for absolute or `..` globs."""
    if not report_glob:
        return None
    if Path(report_glob).is_absolute() or ".." in Path(report_glob).parts:
        return None
    return report_glob


def clear_reports(repo: Path, report_glob: str | None) -> None:
    """Delete report files matching the glob so stale reports are never counted."""
    report_glob = safe_report_glob(report_glob)
    if not report_glob:
        return
    for f in repo.glob(report_glob):
        if f.is_file():
            f.unlink()


def _junit(repo: Path, report_glob: str, exit_code: int) -> TestResult | None:
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    failing: list[str] = []
    parsed = False
    for f in sorted(repo.glob(report_glob)):
        try:
            root = ET.parse(f).getroot()
        except (ET.ParseError, OSError):
            continue
        parsed = True
        for case in root.iter("testcase"):
            name = case.get("name", "")
            prefix = case.get("classname") or case.get("file")
            ident = f"{prefix}::{name}" if prefix else name
            if case.find("failure") is not None:
                counts["failed"] += 1
                failing.append(ident)
            elif case.find("error") is not None:
                counts["errors"] += 1
                failing.append(ident)
            elif case.find("skipped") is not None:
                counts["skipped"] += 1
            else:
                counts["passed"] += 1
    if not parsed or sum(counts.values()) == 0:
        return None
    return _result(*counts.values(), failing, "junit", exit_code)


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_PYTEST_SUMMARY = re.compile(r"^[=\s]*(\d+ [a-z]+.*?)\s+in\s+\d+(?:\.\d+)?s\b", re.M)
_PYTEST_FAIL = re.compile(r"^(?:FAILED|ERROR) (\S+::.+?|\S+\.py)(?: - .*)?$", re.M)


def _counts(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for n, word in re.findall(r"(\d+) (passed|failed|errors?|skipped|todo|total)", text):
        out["errors" if word.startswith("error") else word] = int(n)
    return out


def _pytest(output: str, code: int) -> TestResult | None:
    matches = _PYTEST_SUMMARY.findall(output)
    if not matches:
        return None
    c = _counts(matches[-1])
    if not any(k in c for k in ("passed", "failed", "errors", "skipped")):
        return None
    failing = _PYTEST_FAIL.findall(output)
    return _result(c.get("passed", 0), c.get("failed", 0), c.get("errors", 0),
                   c.get("skipped", 0), failing, "pytest", code)


# `pnpm -r test` and other workspace runners put "<package> <script>: " before every line
_WS_PREFIX = r"(?:\S+ \S+: )?"


def _summed(summaries: list[str]) -> dict[str, int]:
    """A workspace run prints one summary per package: add them up."""
    out: dict[str, int] = {}
    for line in summaries:
        for k, v in _counts(line).items():
            out[k] = out.get(k, 0) + v
    return out


def _jest(output: str, code: int) -> TestResult | None:
    found = re.findall(rf"^{_WS_PREFIX}Tests:\s+(.*)$", output, re.M)
    if not found:
        return None
    c = _summed(found)
    return _result(c.get("passed", 0), c.get("failed", 0), 0,
                   c.get("skipped", 0) + c.get("todo", 0), [], "jest", code)


def _vitest(output: str, code: int) -> TestResult | None:
    found = re.findall(rf"^{_WS_PREFIX}\s*Tests\s{{2,}}(.*)$", output, re.M)
    if not found:
        return None
    c = _summed(found)
    return _result(c.get("passed", 0), c.get("failed", 0), 0,
                   c.get("skipped", 0) + c.get("todo", 0), [], "vitest", code)


def _mocha(output: str, code: int) -> TestResult | None:
    def n(word: str) -> int | None:
        m = re.search(rf"^\s*(\d+) {word}\b", output, re.M)
        return int(m.group(1)) if m else None

    passing, failing, pending = n("passing"), n("failing"), n("pending")
    if passing is None and failing is None:
        return None
    return _result(passing or 0, failing or 0, 0, pending or 0, [], "mocha", code)


def _go(output: str, code: int) -> TestResult | None:
    final: dict[tuple[str, str], str] = {}
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict) or not ev.get("Test"):
            continue
        if ev.get("Action") in ("pass", "fail", "skip"):
            final[(ev.get("Package", ""), ev["Test"])] = ev["Action"]
    if not final:
        return None
    acts = list(final.items())
    failing = [t for (_, t), a in acts if a == "fail"]
    return _result(
        sum(a == "pass" for _, a in acts), len(failing), 0,
        sum(a == "skip" for _, a in acts), failing, "go", code,
    )


def readable_output(output: str) -> str:
    """`go test -json` output as the plain text a developer reads: the `Output` of each output and
    build-output event, plain lines (compiler errors) kept, other events dropped. Any other output
    is returned unchanged."""
    lines, is_go = [], False
    for line in output.splitlines():
        stripped = line.strip()
        ev = None
        if stripped.startswith("{"):
            try:
                ev = json.loads(stripped)
            except ValueError:
                ev = None
        if isinstance(ev, dict) and "Action" in ev:
            is_go = True
            if ev.get("Action") in ("output", "build-output") and ev.get("Output"):
                lines.append(str(ev["Output"]))
            continue
        lines.append(line + "\n")
    return "".join(lines) if is_go else output


_UT_RAN = re.compile(r"^Ran (\d+) tests? in [\d.]+s\s*$", re.M)
_UT_STATUS = re.compile(r"^(?:OK|FAILED)(?: \(([^)]*)\))?\s*$", re.M)
_UT_HEADER = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([^)\s]+)\)", re.M)


def _unittest(output: str, code: int) -> TestResult | None:
    """Python's unittest runner (also Django's): `Ran N tests`, then `OK` or
    `FAILED (failures=1, errors=2, skipped=3)`; failing ids from the `FAIL:`/`ERROR:` headers."""
    runs = _UT_RAN.findall(output)
    if not runs or (sum(map(int, runs)) == 0 and code != 0):  # `NO TESTS RAN` fails as exit code
        return None
    counts = {"failures": 0, "errors": 0, "skipped": 0}
    for detail in _UT_STATUS.findall(output):
        for part in detail.split(","):
            key, _, value = part.strip().partition("=")
            if key in counts and value.isdigit():
                counts[key] += int(value)
    failing: list[str] = []
    for name, where in _UT_HEADER.findall(output):
        # Python 3.11+ prints `test_x (mod.Class.test_x)`, older ones `test_x (mod.Class)`
        test_id = where if where.endswith("." + name) else f"{where}.{name}"
        if test_id not in failing:
            failing.append(test_id)
    failed, errors, skipped = counts["failures"], counts["errors"], counts["skipped"]
    passed = max(sum(map(int, runs)) - failed - errors - skipped, 0)
    return _result(passed, failed, errors, skipped, failing, "unittest", code)


def parse_test_output(
    output: str, exit_code: int, repo: Path | None = None, report_glob: str | None = None
) -> TestResult:
    output = _ANSI.sub("", output)
    report_glob = safe_report_glob(report_glob)
    if repo is not None and report_glob:
        res = _junit(repo, report_glob, exit_code)
        if res:
            return res
    for parser in (_pytest, _jest, _vitest, _mocha, _go, _unittest):
        res = parser(output, exit_code)
        if res:
            return res
    if exit_code != 0:
        return _result(0, 1, 0, 0, [], "exit_code", exit_code)
    return _result(1, 0, 0, 0, [], "exit_code", exit_code)
