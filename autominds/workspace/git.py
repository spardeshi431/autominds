"""Git operations, every command audited through Shell.run."""
from __future__ import annotations

import re
import shlex
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from autominds.events import EventType
from autominds.workspace import gitread
from autominds.workspace.shell import CmdResult, Shell

GIT = 'git -c user.name="AutoMinds Factory" -c user.email=autominds@local'
PUSH_TIMEOUT_S = 120
# git config keys (as git prints them: section and key lowercased) that could redirect or capture
# an authenticated push; set in the repo's own (local or worktree) config they cost the credentials.
# Not core.hooksPath: husky sets it on every `npm install`, and the auth env forces it to
# /dev/null for the push anyway, so no hook ever runs with the credential.
UNSAFE_CONFIG = (r'^(http|url|credential|include|includeif)\.|^remote\..*\.(proxy|vcs|pushurl)$'
                 r'|^extensions\.worktreeconfig$|^core\.(gitproxy|sshcommand|askpass|fsmonitor)$')
SAFE_SCOPES = ("global", "system")  # the user's own proxy and CA settings
SHOW_SCOPE_GIT = (2, 26)  # `git config --show-scope`
CONFIG_UNSAFE = "local git config overrides network settings; pushing without GitHub credentials"
URL_NOT_RUN_REPO = "push URL is not the run's repository; pushing without GitHub credentials"
_SAFE_BRANCH = re.compile(r"\S+")
SCRATCH_EXCLUDES = [".autominds/", ".venv/", "node_modules/", "__pycache__/", "*.pyc",
                    ".pytest_cache/", ".coverage"]


class GitError(Exception):
    def __init__(self, cmd: str, output: str):
        super().__init__(f"git command failed: {cmd}\n{output[-2000:]}")
        self.cmd = cmd
        self.output = output


@dataclass
class PushResult:
    ok: bool
    remote: str | None
    output: str
    sha: str | None = None  # the pushed commit


@dataclass
class ChangedFile:
    path: str
    status: Literal["A", "M", "D", "R"]
    old_path: str | None = None  # set for renames


def _canonical_remote(url: str) -> str:
    u = url.strip().rstrip("/")
    if u.lower().endswith(".git"):
        u = u[:-len(".git")].rstrip("/")
    return u.lower()  # GitHub host, owner and name are case-insensitive


def same_remote(url: str, expected: str | None) -> bool:
    """`url` is the repository `expected` names: case-insensitive, an optional `.git` and an
    optional trailing `/`. No expected repository matches nothing."""
    return (bool(expected) and bool(url.strip())
            and _canonical_remote(url) == _canonical_remote(expected or ""))


def _git_version(output: str) -> tuple[int, int] | None:
    m = re.search(r"git version (\d+)\.(\d+)", output)
    return (int(m.group(1)), int(m.group(2))) if m else None


class Git:
    def __init__(self, shell: Shell, run_id: str, repo: Path, agent: str = "git",
                 remote_env: Callable[[str], dict[str, str]] | None = None,
                 expected_remote: str | None = None):
        self.remote_env = remote_env
        # the run's own repository: the only push URL that gets the GitHub credentials
        self.expected_remote = expected_remote
        self._show_scope: bool | None = None  # this git can run the config check (cached)
        self.shell = shell
        self.run_id = run_id
        self.repo = Path(repo)
        self.agent = agent

    def _run(self, args: str, cwd: Path | None = None, timeout_s: int | None = None,
             env: dict[str, str] | None = None) -> CmdResult:
        return self.shell.run(self.run_id, self.agent, f"{GIT} {args}", cwd or self.repo,
                              timeout_s=timeout_s, env=env or None, trusted=True)

    def _auth_env(self, url: str) -> dict[str, str] | None:
        return self.remote_env(url) if self.remote_env else None

    def _must(self, args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
        r = self._run(args, cwd, env=env)
        if r.exit_code != 0:
            raise GitError(f"git {args}", r.output)
        return r.output

    def clone(self, url: str | None) -> None:
        if url:
            self.repo.parent.mkdir(parents=True, exist_ok=True)
            self._must(f"clone -- {shlex.quote(url)} {shlex.quote(str(self.repo))}", self.repo.parent,
                       env=self._auth_env(url))
            return
        self.repo.mkdir(parents=True, exist_ok=True)
        self._must("init -b main")
        self._must('commit --allow-empty -m "chore: initial empty commit"')

    def exclude(self, patterns: list[str]) -> None:
        path = self.repo / ".git" / "info" / "exclude"
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_text().splitlines() if path.exists() else []
        missing = [p for p in patterns if p not in existing]
        if missing:
            prefix = "\n" if path.exists() and path.read_text() and not path.read_text().endswith("\n") else ""
            with open(path, "a") as f:
                f.write(prefix + "\n".join(missing) + "\n")

    def current_branch(self) -> str:
        return self._must("rev-parse --abbrev-ref HEAD").strip()

    def checkout(self, branch: str) -> None:
        self._must(f"checkout {shlex.quote(branch)}")

    def checkout_new(self, branch: str, base: str) -> None:
        self._must(f"checkout -B {shlex.quote(branch)} {shlex.quote(base)}")

    def ensure_branch(self, name: str) -> None:
        """Check out `name`, creating it if needed; an empty clone gets an initial empty commit."""
        if self._run("rev-parse --verify --quiet HEAD").exit_code != 0:
            self._must(f"checkout -b {shlex.quote(name)}")
            self._must('commit --allow-empty -m "chore: initial empty commit"')
        elif self._run(f"rev-parse --verify --quiet {shlex.quote('refs/heads/' + name)}").exit_code == 0:
            self.checkout(name)
        elif self._run(f"rev-parse --verify --quiet {shlex.quote('refs/remotes/origin/' + name)}").exit_code == 0:
            self.checkout_new(name, f"origin/{name}")
        else:
            self.checkout_new(name, "HEAD")

    def resolve(self, ref: str) -> str:
        """The commit sha a ref (branch name or sha) points at now."""
        return self._must(f"rev-parse --verify {shlex.quote(ref + '^{commit}')}").strip()

    def head_sha(self) -> str:
        return self._must("rev-parse HEAD").strip()

    def commit_all(self, message: str) -> str | None:
        self._must("add -A")
        if self._run("diff --cached --quiet").exit_code == 0:
            return None
        self._must(f"commit -m {shlex.quote(message)}")
        return self.head_sha()

    def merge_no_ff(self, branch: str, into: str, message: str) -> str:
        self.checkout(into)
        r = self._run(f"merge --no-ff {shlex.quote(branch)} -m {shlex.quote(message)}")
        if r.exit_code != 0:
            self._run("merge --abort")
            raise GitError(f"git merge --no-ff {branch}", r.output)
        return self.head_sha()

    def commits_ahead(self, base: str, branch: str) -> int:
        return int(self._must(f"rev-list --count {shlex.quote(base)}..{shlex.quote(branch)}").strip())

    def has_remote(self) -> bool:
        return bool(self._remotes())

    def _remotes(self) -> list[str]:
        r = self._run("remote")
        return r.output.split() if r.exit_code == 0 else []

    def _push_env(self, remote: str) -> dict[str, str] | None:
        """The auth env for a push to `remote`, or None: no factory or no GitHub connection (then
        exactly the pre-feature commands), not GitHub, a push URL other than the run's own
        repository, or local git settings that could redirect or capture the connection (which
        the agent could have planted). Fails closed."""
        if self.remote_env is None:
            return None
        has_token = getattr(self.remote_env, "has_token", None)
        if has_token is not None and not has_token():
            return None
        r = self._run(f"remote get-url --push --all {shlex.quote(remote)}")
        urls = [u.strip() for u in r.output.splitlines() if u.strip()] if r.exit_code == 0 else []
        env = self.remote_env(urls[0]) if urls else None
        if not env:
            return None
        if not all(same_remote(u, self.expected_remote) for u in urls):  # a push goes to every URL
            self._decide(URL_NOT_RUN_REPO)
            return None
        if not self._config_safe():
            self._decide(CONFIG_UNSAFE)
            return None
        return env

    def _config_safe(self) -> bool:
        """No local or worktree config key (includes followed) that could redirect or capture the
        connection. One command, without the auth env; an error or an old git counts as unsafe."""
        if self._show_scope is None:
            v = self._run("--version")
            version = _git_version(v.output) if v.exit_code == 0 else None
            self._show_scope = version is not None and version >= SHOW_SCOPE_GIT
        if not self._show_scope:
            return False
        r = self._run("config --show-scope --includes --name-only --get-regexp "
                      + shlex.quote(UNSAFE_CONFIG))
        if r.exit_code == 1:  # no key matched
            return True
        if r.exit_code != 0:
            return False
        scopes = [line.split("\t", 1)[0].strip() for line in r.output.splitlines() if line.strip()]
        return all(scope in SAFE_SCOPES for scope in scopes)

    def _decide(self, summary: str) -> None:
        self.shell.bus.emit(self.run_id, EventType.DECISION, self.agent, summary)

    def _push_failed(self, branch: str, tail: str) -> bool:
        self.shell.db.update("runs", {"id": self.run_id}, push_failing=1)
        self.shell.bus.emit(self.run_id, EventType.GIT_PUSH_FAILED, self.agent,
                            f"push of {branch} failed", branch=branch, output=tail[-2000:])
        return False

    def push(self, branch: str) -> bool:
        return self.push_result(branch).ok

    def push_result(self, branch: str) -> PushResult:
        """`git push <remote> <branch>` (origin, else the first remote), authenticated like every
        push, with its events and the run's `push_failing` flag. Never raises."""
        remote = None
        try:
            remotes = self._remotes()
            if not remotes:
                self._push_failed(branch, "no remote configured")
                return PushResult(False, None, "no remote configured")
            remote = "origin" if "origin" in remotes else remotes[0]
            r = self._run(f"push {shlex.quote(remote)} {shlex.quote(branch)}",
                          timeout_s=PUSH_TIMEOUT_S, env=self._push_env(remote))
        except Exception as e:  # noqa: BLE001 - push must never crash a run (CommandDenied too)
            self._push_failed(branch, f"{type(e).__name__}: {e}")
            return PushResult(False, remote, f"{type(e).__name__}: {e}")
        if r.exit_code != 0:
            self._push_failed(branch, r.output)
            return PushResult(False, remote, r.output[-2000:])
        self.shell.db.update("runs", {"id": self.run_id}, push_failing=0)
        self.shell.bus.emit(self.run_id, EventType.GIT_PUSH, self.agent,
                            f"pushed {branch} to {remote}", branch=branch, remote=remote)
        return PushResult(True, remote, r.output[-2000:])

    def snapshot(self, path: Path, ref: str) -> None:
        """A detached worktree of `ref` at `path` (replacing an earlier one): a stable copy of
        the shipped code while the run keeps working in its own checkout."""
        path = Path(path)
        self._run(f"worktree remove --force {shlex.quote(str(path))}")
        if path.exists():
            shutil.rmtree(path)
        self._run("worktree prune")
        self._must(f"worktree add --force --detach {shlex.quote(str(path))} {shlex.quote(ref)}")

    def push_ref(self, local_branch: str, remote_branch: str) -> tuple[bool, str]:
        """Fast-forward push of `local:refs/heads/remote` (never forced). Leaves `runs.push_failing`
        alone; returns success and the output tail."""
        if any(not _SAFE_BRANCH.fullmatch(b) or b[0] in "+-" or ".." in b
               for b in (local_branch, remote_branch)):
            return False, "invalid branch name"
        try:
            remotes = self._remotes()
            if not remotes:
                return False, "no remote configured"
            remote = "origin" if "origin" in remotes else remotes[0]
            refspec = f"{local_branch}:refs/heads/{remote_branch}"
            r = self._run(f"push {shlex.quote(remote)} {shlex.quote(refspec)}",
                          timeout_s=PUSH_TIMEOUT_S, env=self._push_env(remote))
        except Exception as e:  # noqa: BLE001 - a PR push must never crash a run
            return False, f"{type(e).__name__}: {e}"
        return r.exit_code == 0, r.output[-2000:]

    def stage_all(self) -> None:
        self._must("add -A")

    @staticmethod
    def _range(base: str, head: str | None) -> str:
        """`head=None` compares the index against base (uncommitted, staged work)."""
        return f"--cached {shlex.quote(base)}" if head is None else f"{shlex.quote(base)} {shlex.quote(head)}"

    def diff(self, base: str, head: str | None = "HEAD", context: int | None = None) -> str:
        """`context`: lines of unchanged code around each change (git's default is 3)."""
        wide = "" if context is None else f" -U{int(context)}"
        return self._must(f"diff{wide} {self._range(base, head)}")

    def changed_files(self, base: str, head: str | None = "HEAD") -> list[ChangedFile]:
        out = self._must(f"diff --name-status -M {self._range(base, head)}")
        files = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            status = parts[0][0]
            if status == "R":
                files.append(ChangedFile(parts[-1], "R", old_path=parts[1]))
            elif status in ("A", "M", "D"):
                files.append(ChangedFile(parts[1], status))
            else:  # C, T, etc. treated as modifications
                files.append(ChangedFile(parts[-1], "M"))
        return files

    def show_file(self, ref: str, path: str) -> str | None:
        r = self._run(f"show {shlex.quote(f'{ref}:{path}')}")
        return r.output if r.exit_code == 0 else None

    def reset_hard(self, ref: str = "HEAD") -> None:
        self._must(f"reset --hard {shlex.quote(ref)}")
        self._must("clean -fd")


# ---------------------------------------------------------------- read-only status (portal)

_USERINFO = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/@]*@", re.IGNORECASE)


def strip_credentials(url: str | None) -> str | None:
    """A remote url without user:token@ (scp-style git@host:path keeps its user)."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return _USERINFO.sub(r"\1", url)
    if parts.scheme and parts.netloc and "@" in parts.netloc:
        return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))
    return url


@dataclass
class CommitInfo:
    sha: str
    subject: str
    author: str
    date: str


@dataclass
class GitStatus:
    branch: str
    head_sha: str | None = None
    current_branch: str | None = None  # what the workspace has checked out now
    remote: str | None = None
    remote_url: str | None = None  # credentials stripped
    remote_sha: str | None = None  # the remote-tracking ref: the last fetched or pushed commit
    ahead: int = 0  # commits on `branch` not on the remote (all of them when it has none)
    behind: int = 0
    dirty: bool = False
    commits: list[CommitInfo] = field(default_factory=list)


COMMITS_MAX = 200


def _git(repo: Path, *args: str) -> str | None:
    try:
        out, _ = gitread.run(repo, list(args))
    except gitread.GitReadError:
        return None
    return out.strip()


def read_status(repo: Path, branch: str, base: str | None = None) -> GitStatus:
    """Branch, head, remote and ahead/behind of `branch` in a run's workspace, and the commits
    since `base` (the run's start). Read-only and unaudited: never fetches, never changes state."""
    repo = Path(repo)
    st = GitStatus(branch=branch)
    st.head_sha = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}")
    st.current_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    st.dirty = bool(_git(repo, "status", "--porcelain", "--untracked-files=no"))
    remotes = (_git(repo, "remote") or "").split()
    if remotes:
        st.remote = "origin" if "origin" in remotes else remotes[0]
        st.remote_url = strip_credentials(_git(repo, "remote", "get-url", st.remote))
        st.remote_sha = _git(repo, "rev-parse", "--verify", "--quiet",
                             f"refs/remotes/{st.remote}/{branch}^{{commit}}") or None
    if st.head_sha:
        if st.remote_sha:
            counts = (_git(repo, "rev-list", "--left-right", "--count",
                           f"{st.remote_sha}...{st.head_sha}") or "0 0").split()
            st.behind, st.ahead = int(counts[0]), int(counts[1])
        else:
            st.ahead = int(_git(repo, "rev-list", "--count", st.head_sha) or 0)
        span = f"{base}..{st.head_sha}" if base else st.head_sha
        log = _git(repo, "log", f"--max-count={COMMITS_MAX}", "--format=%H%x1f%s%x1f%an%x1f%aI",
                   "--end-of-options", span) or ""
        for line in log.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                st.commits.append(CommitInfo(*parts))
    return st
