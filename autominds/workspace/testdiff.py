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


_HTTP_VERB = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)$", re.IGNORECASE)
_PARAM_CHARS = set("{}<>:[]*")
_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
# `$PORT`, `${PORT}`, `${PORT:-8080}`: code reads the variable by name (os.Getenv("PORT"),
# process.env.PORT, os.environ["PORT"]), never as `$PORT` outside shell scripts
_ENV_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)(?::?[-=?+][^}]*)?\}?")
_FLAG = re.compile(r"(?<![\w-])-{1,2}([A-Za-z][\w-]*)")
_ERE_SPECIAL = set(".[]{}()*+?^$|\\")
_BEFORE_SEG, _AFTER_SEG = "(^|[/\"'`^])", "($|[/\"'`?#$)])"
# words that precede the name in a signature or a description, never the name itself
_NOT_NAMES = {"def", "async", "class", "function", "func", "fn", "public", "private", "protected",
              "static", "final", "abstract", "export", "exported", "default", "const", "let", "var",
              "interface", "type", "struct", "enum", "record", "void", "new", "module", "method"}
DOC_SUFFIXES = (".md", ".rst", ".adoc")


def _ere(text: str) -> str:
    return "".join("\\" + ch if ch in _ERE_SPECIAL else ch for ch in text)


def route_pattern(value: str) -> str | None:
    """An ERE matching the route's most specific static path segment in code, or None when the
    route has no static segment (e.g. `GET /{code}`) and cannot be checked statically.

    Accepts the analyst's phrasings: `POST /shorten`, `GET /stats/{code}`, `/items?x=<int>`,
    full URLs, and every path-parameter syntax (`{x}`, `:x`, `<x>`, `<int:x>`, `[x]`, `*`). The
    segment alone is matched so that routers mounted under a prefix (Express `app.use`, Spring
    class-level `@RequestMapping`, Flask/FastAPI prefixes) still count.
    """
    tokens = [t.strip("`'\",;()") for t in value.split()]
    tokens = [re.sub(r"^[A-Za-z][\w+.-]*://[^/]*", "", t) for t in tokens if t]
    tokens = [t for t in tokens if t and not _HTTP_VERB.match(t)]
    path = next((t for t in tokens if t.startswith("/")), None)
    if path is None:
        path = next((t for t in tokens if "/" in t), None)
    if path is None:
        return None
    path = re.split(r"[?#]", path, maxsplit=1)[0]
    static = [s for s in path.split("/") if s and not (_PARAM_CHARS & set(s)) and s != "."]
    if not static:
        return None
    seg = max(static, key=len)
    return _BEFORE_SEG + _ere(seg) + _AFTER_SEG


def symbol_name(value: str) -> str | None:
    """The bare identifier of a symbol or field: `def shorten(url: str) -> str` -> `shorten`,
    `TodoStore.add_todo` -> `add_todo`, `app.main:app` -> `app`, `hits: int` -> `hits`."""
    v = value.strip()
    ticked = re.findall(r"`([^`]+)`", v)
    if ticked:
        v = ticked[0]
    if "(" in v:
        v = v.split("(", 1)[0]
    else:
        v = re.split(r":\s", v, maxsplit=1)[0]  # `name: type`, but not `module:attr`
    names = [n for n in _IDENT.findall(v) if n not in _NOT_NAMES]
    return names[-1] if names else None


def _flag_name(value: str) -> str | None:
    flags = _FLAG.findall(value)
    return max(flags, key=len) if flags else None


# the factory's own hand-in (FACTORY.md, factory-logs/) quotes the contract: never evidence of code
GREP_EXCLUDE = " -- . ':(exclude)factory-logs' ':(exclude)FACTORY.md'"


def _grep_args(item: ContractItem) -> str | None:
    """git grep arguments that find the item in code, the factory's hand-in files left out; None
    when it cannot be checked statically (left to the reviewer and final QA)."""
    args = _grep_pattern(item)
    return None if args is None else args + GREP_EXCLUDE


def _grep_pattern(item: ContractItem) -> str | None:
    env = _ENV_VAR.fullmatch(item.value.strip().strip("`"))
    if env and item.kind not in ("route", "file"):
        return f"-w -F -e {shlex.quote(env.group(1))}"
    if item.kind == "route":
        pat = route_pattern(item.value)
        return None if pat is None else f"-E -e {shlex.quote(pat)}"
    if item.kind == "response_shape":
        return None
    if item.kind in ("symbol", "field"):
        name = symbol_name(item.value)
        return None if name is None else f"-w -F -e {shlex.quote(name)}"
    if item.kind == "cli_flag":
        name = _flag_name(item.value) or symbol_name(item.value)
        return None if name is None else f"-w -F -e {shlex.quote(name)}"
    value = item.value.strip().strip("`")
    if not value or len(value.split()) > 1:  # a sentence, not a name
        return None
    return f"-F -e {shlex.quote(value)}"


# extensions a doc file may carry when a contract names it bare ("README", "LICENSE")
DOC_FILE_SUFFIXES = (".md", ".markdown", ".rst", ".txt", ".adoc")


def _file_found(repo: Path, value: str) -> bool:
    rel = value.strip().strip("`")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    if any(ch in rel for ch in "*?["):
        return any(True for _ in repo.glob(rel))
    path = repo / rel
    if path.exists():
        return True
    # a contract may name a doc file without its extension ("README" for README.md)
    if PurePosixPath(rel).suffix or not path.parent.is_dir():
        return False
    stem = path.name.lower()
    return any(p.is_file() and p.stem.lower() == stem and p.suffix.lower() in DOC_FILE_SUFFIXES
               for p in path.parent.iterdir())


def _names_a_file(repo: Path, value: str) -> bool:
    """An `other` item that is one path-like token naming a file the repo has ("README.md",
    "Dockerfile"): the analyst filed a file under `other`, and the file is what it asks for.
    Grepping the code for its name could never pass: a doc file's mention of itself is not counted
    and a Dockerfile does not name itself."""
    rel = value.strip().strip("`")
    if not rel or len(rel.split()) > 1 or any(ch in rel for ch in "*?["):
        return False
    return _file_found(repo, rel)


def items_only_in_tests(repo: Path, items: list[ContractItem]) -> list[str]:
    """Ids of symbol/field items that the repo has only in test files: an existing test helper the
    analyst picked up from the code, never something the feature's code will define."""
    out = []
    for item in items:
        if item.kind not in ("symbol", "field") or (args := _grep_args(item)) is None:
            continue
        p = subprocess.run(f"git grep -l {args}", shell=True, cwd=repo, capture_output=True,
                           text=True, errors="replace", check=False)
        files = p.stdout.splitlines() if p.returncode == 0 else []
        if files and all(is_test_file(f) for f in files):
            out.append(item.id)
    return out


def check_contract(repo: Path, items: list[ContractItem], shell: Shell | None = None,
                   run_id: str | None = None, task_id: int | None = None,
                   errors: list[str] | None = None) -> list[str]:
    """Ids of contract items not found: files must exist; routes, symbols, fields and
    single-token items must appear in a non-test, non-doc file, flags in any non-test file,
    normalised by kind (see `_grep_args`). Response shapes and prose are not grepped.

    With `shell`, git grep is audited (agent "gate"). A grep error (exit > 1) counts the item as
    missing and, if `errors` is given, its id is appended there.
    """
    missing = []
    for item in items:
        if item.kind == "file":
            found = _file_found(repo, item.value)
        elif item.kind == "other" and _names_a_file(repo, item.value):
            found = True
        elif (args := _grep_args(item)) is None:
            found = True
        else:
            cmd = f"git grep -l {args}"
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
                # a flag may belong to the run command, documented in the README or a run
                # config rather than parsed by the code: any non-test file counts for it
                docs_ok = item.kind == "cli_flag"
                found = any(not is_test_file(f) and (docs_ok or not f.lower().endswith(DOC_SUFFIXES))
                            for f in out.splitlines())
        if not found:
            missing.append(item.id)
    return missing
