"""Self-check a bench problem: hidden tests fail on the starting repo, pass with reference.patch.

    .venv/bin/python scripts/check_problem.py bench/problems/<name> [more dirs...]

For each problem, in a temp dir: copy repo/ (git init + commit), install with the command the
factory's detector picks (falls back to none), copy the hidden tests, run hidden_cmd and parse it
the way the bench does. "red" is the starting repo, "ref" the same with reference.patch applied.
A good problem shows red with new-feature failures and ref with every hidden test passing.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from autominds.bench import _copy_ignore, load_problem, parse_hidden_result
from autominds.workspace.detect import detect_commands
from autominds.workspace.testparse import clear_reports

TIMEOUT_S = 900


def _sh(cmd: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                          timeout=TIMEOUT_S, check=False)


def _variant(problem, base: Path, name: str, patch: Path | None) -> str:
    work = base / name
    shutil.copytree(problem.repo_dir, work, ignore=_copy_ignore(problem.repo_dir))
    ident = "-c user.name=check -c user.email=check@local"
    _sh(f"git init -q && git add -A && git {ident} commit -qm start", work)
    if patch is not None:
        res = _sh(f"git apply {patch}", work)
        if res.returncode != 0:
            return f"{name}: reference.patch does not apply: {res.stderr.strip()[:300]}"
    install = detect_commands(work).install
    if install:
        res = _sh(install, work)
        if res.returncode != 0:
            return f"{name}: install failed ({install}): {res.stderr.strip()[-300:]}"
    shutil.copytree(problem.hidden_tests_dir, work / problem.hidden_copy_to, dirs_exist_ok=True)
    from autominds.bench import report_glob_for
    clear_reports(work, report_glob_for(work))
    res = _sh(problem.hidden_cmd, work)
    parsed = parse_hidden_result(work, res.stdout + res.stderr, res.returncode)
    if parsed is None:
        return f"{name}: hidden output unparsable (exit {res.returncode}): {res.stdout[-300:]}"
    return f"{name}: {parsed.passed}/{parsed.total} passed ({parsed.parsed_from})"


def check(dir_: Path) -> bool:
    problem = load_problem(dir_)
    patch = problem.dir / "reference.patch"
    with tempfile.TemporaryDirectory(prefix=f"check-{problem.name}-") as tmp:
        red = _variant(problem, Path(tmp), "red", None)
        ref = _variant(problem, Path(tmp), "ref", patch) if patch.is_file() else "ref: no reference.patch"
    print(f"{problem.name}\n  {red}\n  {ref}")
    head = ref.split(" ", 2)[1] if ref.startswith("ref: ") and "/" in ref else ""
    passed, _, total = head.partition("/")
    return bool(total) and passed == total and total != "0"


if __name__ == "__main__":
    ok = [check(Path(d)) for d in sys.argv[1:]]
    sys.exit(0 if ok and all(ok) else 1)
