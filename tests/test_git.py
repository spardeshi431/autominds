import subprocess

import pytest

from autominds.workspace.git import Git, GitError
from autominds.workspace.shell import Shell


@pytest.fixture
def shell(db, bus):
    return Shell(db, bus, [r"\bsudo\b"])


@pytest.fixture
def git(shell, tmp_path):
    g = Git(shell, "r1", tmp_path / "repo")
    g.clone(None)
    return g


def _write(git, name, text="x\n"):
    (git.repo / name).write_text(text)


def test_git_branch_commit_merge_roundtrip(git):
    git.checkout_new("autominds/task-1", "main")
    _write(git, "a.txt")
    sha = git.commit_all("feat(task-1): add a")
    assert sha and len(sha) == 40
    git.merge_no_ff("autominds/task-1", "main", "merge task-1")
    assert git.current_branch() == "main"
    log = git.shell.run("r1", "t", "git log --merges --oneline", git.repo).output
    assert "merge task-1" in log
    files = git.changed_files("main~1")
    assert [(f.path, f.status) for f in files] == [("a.txt", "A")]


def test_commit_all_returns_none_when_clean(git):
    assert git.commit_all("chore: nothing") is None


def test_push_without_remote_returns_false_and_flags(git, db, bus):
    db.insert("runs", id="r1", push_failing=0)
    assert git.push("main") is False
    assert db.one("SELECT push_failing FROM runs WHERE id='r1'")["push_failing"] == 1
    assert db.one("SELECT * FROM events WHERE type='git.push_failed'")


def test_push_to_bare_remote_succeeds(git, db, tmp_path):
    db.insert("runs", id="r1", push_failing=1)
    bare = tmp_path / "remote.git"
    git.shell.run("r1", "t", f"git init --bare -b main {bare}", tmp_path)
    git.shell.run("r1", "t", f"git remote add origin {bare}", git.repo)
    assert git.has_remote()
    assert git.push("main") is True
    assert db.one("SELECT push_failing FROM runs WHERE id='r1'")["push_failing"] == 0
    assert db.one("SELECT * FROM events WHERE type='git.push'")


def test_push_failure_never_raises(git, db, tmp_path):
    db.insert("runs", id="r1", push_failing=0)
    git.shell.run("r1", "t", f"git remote add origin {tmp_path / 'nope.git'}", git.repo)
    assert git.push("main") is False
    assert db.one("SELECT push_failing FROM runs WHERE id='r1'")["push_failing"] == 1


def test_exclude_appends_patterns(git):
    git.exclude([".autominds/"])
    git.exclude([".autominds/", ".venv/"])
    text = (git.repo / ".git/info/exclude").read_text().splitlines()
    assert text.count(".autominds/") == 1 and ".venv/" in text


def test_test_reports_at_the_root_are_never_committed(git):
    """ts-nest-tasks: the developer ran jest's junit reporter without the output dir, and the
    merge committed a 225-line junit.xml into the delivered repo. A source folder named like a
    report folder deeper in the tree is still code."""
    from autominds.workspace.git import SCRATCH_EXCLUDES
    git.exclude(SCRATCH_EXCLUDES)
    _write(git, "junit.xml", "<testsuites/>\n")
    for d in ("coverage", "test-results", "src/coverage"):
        (git.repo / d).mkdir(parents=True)
    (git.repo / "coverage/lcov.info").write_text("x\n")
    (git.repo / "test-results/r.xml").write_text("x\n")
    (git.repo / "src/coverage/report.py").write_text("x = 1\n")
    git.commit_all("feat: work")
    files = git.shell.run("r1", "t", "git ls-files", git.repo).output.split()
    assert "src/coverage/report.py" in files
    assert not {"junit.xml", "coverage/lcov.info", "test-results/r.xml"} & set(files)


def test_merge_conflict_raises_and_aborts(git):
    _write(git, "f.txt", "base\n")
    git.commit_all("chore: base")
    git.checkout_new("b1", "main")
    _write(git, "f.txt", "one\n")
    git.commit_all("feat: one")
    git.checkout_new("b2", "main")
    _write(git, "f.txt", "two\n")
    git.commit_all("feat: two")
    git.checkout("main")
    git.merge_no_ff("b1", "main", "m1")
    with pytest.raises(GitError):
        git.merge_no_ff("b2", "main", "m2")
    assert git.shell.run("r1", "t", "git status --porcelain", git.repo).output == ""


def test_show_file_reset_and_rename(git):
    _write(git, "a.txt", "v1\n")
    git.commit_all("chore: a")
    assert git.show_file("HEAD", "a.txt") == "v1\n"
    assert git.show_file("HEAD", "missing") is None
    git.exclude(["keep/"])
    (git.repo / "keep").mkdir()
    (git.repo / "keep/k").write_text("k")
    _write(git, "a.txt", "v2\n")
    _write(git, "junk.txt")
    git.reset_hard()
    assert (git.repo / "a.txt").read_text() == "v1\n"
    assert not (git.repo / "junk.txt").exists() and (git.repo / "keep/k").exists()
    git.shell.run("r1", "t", "git mv a.txt b.txt", git.repo)
    git.commit_all("chore: rename")
    fs = git.changed_files("HEAD~1")
    assert [(f.path, f.status) for f in fs] == [("b.txt", "R")]


def test_commit_message_with_deny_word_and_shell_chars_is_verbatim(git):
    msg = 'fix: remove sudo usage "quoted" $(echo pwned)\nline2'
    _write(git, "m.txt")
    assert git.commit_all(msg)
    out = git.shell.run("r1", "t", "git log -1 --format=%B", git.repo).output
    assert out.strip() == msg


def test_diff_and_changed_files_against_index(git):
    _write(git, "keep.txt", "one\n")
    git.commit_all("base")
    base = git.head_sha()
    _write(git, "keep.txt", "one\ntwo\n")
    _write(git, "new.txt")
    git.stage_all()
    assert {(c.path, c.status) for c in git.changed_files(base, None)} == {("keep.txt", "M"), ("new.txt", "A")}
    assert "+two" in git.diff(base, None)
    assert git.diff(base) == ""  # HEAD default still compares committed state


def test_diff_with_context_shows_more_lines(git):
    lines = [f"line {n}\n" for n in range(1, 31)]
    _write(git, "long.txt", "".join(lines))
    git.commit_all("base")
    base = git.head_sha()
    lines[14] = "changed\n"
    _write(git, "long.txt", "".join(lines))
    git.stage_all()
    wide, plain = git.diff(base, None, context=20), git.diff(base, None)
    assert "+changed" in wide and " line 1\n" in wide and " line 30\n" in wide
    assert " line 1\n" not in plain and " line 30\n" not in plain


def test_commits_ahead(git):
    git.checkout_new("autominds/task-1", "main")
    assert git.commits_ahead("main", "autominds/task-1") == 0
    _write(git, "a.txt")
    git.commit_all("feat: a")
    assert git.commits_ahead("main", "autominds/task-1") == 1


def _origin_with_develop(tmp_path):
    src = tmp_path / "origin"
    src.mkdir()
    ident = ["-c", "user.name=t", "-c", "user.email=t@local"]
    for args in (["init", "-q", "-b", "main"], [*ident, "commit", "-q", "--allow-empty", "-m", "base"],
                 ["checkout", "-q", "-b", "develop"],
                 [*ident, "commit", "-q", "--allow-empty", "-m", "dev only"], ["checkout", "-q", "main"]):
        subprocess.run(["git", *args], cwd=src, check=True, capture_output=True)
    return src


def test_ensure_branch_on_empty_clone(shell, tmp_path):
    bare = tmp_path / "empty.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    g = Git(shell, "r1", tmp_path / "work")
    g.clone(str(bare))
    g.ensure_branch("main")
    assert g.current_branch() == "main"
    out = g.shell.run("r1", "t", "git log --format=%s", g.repo).output
    assert out.strip() == "chore: initial empty commit"


def test_ensure_branch_existing_and_missing(git):
    git.ensure_branch("develop")
    assert git.current_branch() == "develop"
    assert git.commits_ahead("main", "develop") == 0
    git.ensure_branch("main")
    assert git.current_branch() == "main"


def test_ensure_branch_uses_remote_branch(shell, tmp_path):
    src = _origin_with_develop(tmp_path)
    g = Git(shell, "r1", tmp_path / "work")
    g.clone(str(src))
    g.ensure_branch("develop")
    assert g.current_branch() == "develop"
    remote_dev = subprocess.run(["git", "rev-parse", "develop"], cwd=src, capture_output=True,
                                text=True, check=True).stdout.strip()
    assert g.head_sha() == remote_dev


def test_changed_files_unquotes_unusual_paths(git):
    # git C-quotes a path with a newline, quote or non-ASCII byte; callers open it on disk
    _write(git, "keep.txt", "one\n")
    git.commit_all("base")
    base = git.head_sha()
    odd = ["\n/abs/auto-planning-new.test.ts", 'say "hi".test.ts', "café.test.ts"]
    for name in odd:
        (git.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (git.repo / name).write_text("x\n")
    git.stage_all()
    paths = {c.path for c in git.changed_files(base, None)}
    assert paths == set(odd)
    assert all((git.repo / p).is_file() for p in paths)
