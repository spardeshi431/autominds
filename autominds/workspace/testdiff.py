"""Test-change rule helpers and contract-name check used by the Gate."""
from __future__ import annotations

import re
import shlex
import subprocess
from collections import Counter
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

from autominds.artifacts import ContractItem
from autominds.workspace.git import Git
from autominds.workspace.shell import Shell

_TEST_NAME = re.compile(r"(^test_.*\.py$|_test\.py$|\.test\.[jt]sx?$|\.spec\.[jt]sx?$|_test\.go$)")
_TEST_DIRS = {"test", "tests", "__tests__"}
_DEF = re.compile(r"\bdef test_|(?<![\w.])it\(|(?<![\w.])test\(|@Test\b|\bfunc Test")
SKIP_MARKERS = ("@pytest.mark.skip", "pytest.skip(", ".skip(", "xit(", "xdescribe(",
                "@Disabled", "@Ignore", "t.Skip(")


class TestChanges(BaseModel):
    __test__ = False  # not a pytest class

    deleted: list[str] = Field(default_factory=list)
    removed_defs: dict[str, int] = Field(default_factory=dict)
    skipped_added: list[str] = Field(default_factory=list)
    modified_existing: list[str] = Field(default_factory=list)


def is_test_file(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(_TEST_NAME.search(p.name)) or any(part in _TEST_DIRS for part in p.parts[:-1])


def count_test_defs(text: str, path: str) -> int:
    return len(_DEF.findall(text))


def find_skip_markers(text: str) -> list[str]:
    """One entry per occurrence, so callers can compare counts between two versions."""
    return [m for m in SKIP_MARKERS for _ in range(text.count(m))]


def analyze_test_changes(git: Git, base_ref: str) -> TestChanges:
    """Compare the staged index against base_ref (callers stage first)."""
    out = TestChanges()
    for cf in git.changed_files(base_ref, None):
        old_path = cf.old_path if cf.status == "R" else cf.path
        old_is_test = is_test_file(old_path or "")
        if cf.status == "D" or (cf.status == "R" and old_is_test and not is_test_file(cf.path)):
            if old_is_test and git.show_file(base_ref, old_path or cf.path) is not None:
                out.deleted.append(old_path or cf.path)
            continue
        if not is_test_file(cf.path):
            continue
        new_text = (git.repo / cf.path).read_text(errors="replace")
        base_text = git.show_file(base_ref, old_path) if cf.status in ("M", "R") and old_path else None
        if cf.status == "M" and base_text is not None:
            out.modified_existing.append(cf.path)
        if base_text is not None:
            lost = count_test_defs(base_text, cf.path) - count_test_defs(new_text, cf.path)
            if lost > 0:
                out.removed_defs[cf.path] = lost
        before, after = Counter(find_skip_markers(base_text or "")), Counter(find_skip_markers(new_text))
        out.skipped_added += [f"{cf.path}: {m}" for m in after if after[m] > before[m]]
    return out


def check_contract(repo: Path, items: list[ContractItem], shell: Shell | None = None,
                   run_id: str | None = None, task_id: int | None = None,
                   errors: list[str] | None = None) -> list[str]:
    """Ids of contract items not found: files must exist, everything else must appear in a non-test file.

    With `shell`, git grep is audited (agent "gate"). A grep error (exit > 1) counts the item as
    missing and, if `errors` is given, its id is appended there.
    """
    missing = []
    for item in items:
        if item.kind == "file":
            found = (repo / item.value).exists()
        else:
            cmd = f"git grep -l -F -e {shlex.quote(item.value)}"
            if shell is not None:
                r = shell.run(run_id or "", "gate", cmd, repo, task_id=task_id, trusted=True)
                code, out = r.exit_code, r.output
            else:
                p = subprocess.run(cmd, shell=True, cwd=repo, capture_output=True, text=True,
                                   errors="replace")
                code, out = p.returncode, p.stdout
            if code > 1:
                if errors is not None:
                    errors.append(item.id)
                found = False
            else:
                found = any(not is_test_file(f) for f in out.splitlines())
        if not found:
            missing.append(item.id)
    return missing
