"""Git operations, every command audited through Shell.run."""
from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from autominds.events import EventType
from autominds.workspace.shell import CmdResult, Shell

GIT = 'git -c user.name="AutoMinds Factory" -c user.email=autominds@local'
PUSH_TIMEOUT_S = 120
UNSAFE_LOCAL_CONFIG = r'^(http|url|credential)\.|^core\.(gitproxy|sshcommand)$'
_SAFE_BRANCH = re.compile(r"\S+")
SCRATCH_EXCLUDES = [".autominds/", ".venv/", "node_modules/", "__pycache__/", "*.pyc",
                    ".pytest_cache/", ".coverage"]


class GitError(Exception):
    def __init__(self, cmd: str, output: str):
        super().__init__(f"git command failed: {cmd}\n{output[-2000:]}")
        self.cmd = cmd
        self.output = output


@dataclass
class ChangedFile:
    path: str
    status: Literal["A", "M", "D", "R"]
    old_path: str | None = None  # set for renames


class Git:
    def __init__(self, shell: Shell, run_id: str, repo: Path, agent: str = "git",
                 remote_env: Callable[[str], dict[str, str]] | None = None):
        self.remote_env = remote_env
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
        """The auth env for a push to `remote`, or None (no factory, not GitHub, or the repo's own
        config overrides network settings, which the agent could have planted)."""
        if self.remote_env is None:
            return None
        r = self._run(f"remote get-url --push {shlex.quote(remote)}")
        env = self.remote_env(r.output.strip()) if r.exit_code == 0 else None
        if not env:
            return None
        if self._run(f"config --local --name-only --get-regexp {shlex.quote(UNSAFE_LOCAL_CONFIG)}"
                     ).exit_code == 0:
            self.shell.bus.emit(self.run_id, EventType.DECISION, self.agent,
                                "local git config overrides network settings; "
                                "pushing without GitHub credentials")
            return None
        return env

    def _push_failed(self, branch: str, tail: str) -> bool:
        self.shell.db.update("runs", {"id": self.run_id}, push_failing=1)
        self.shell.bus.emit(self.run_id, EventType.GIT_PUSH_FAILED, self.agent,
                            f"push of {branch} failed", branch=branch, output=tail[-2000:])
        return False

    def push(self, branch: str) -> bool:
        try:
            remotes = self._remotes()
            if not remotes:
                return self._push_failed(branch, "no remote configured")
            remote = "origin" if "origin" in remotes else remotes[0]
            r = self._run(f"push {shlex.quote(remote)} {shlex.quote(branch)}",
                          timeout_s=PUSH_TIMEOUT_S, env=self._push_env(remote))
        except Exception as e:  # push must never crash a run (includes CommandDenied)
            return self._push_failed(branch, f"{type(e).__name__}: {e}")
        if r.exit_code != 0:
            return self._push_failed(branch, r.output)
        self.shell.db.update("runs", {"id": self.run_id}, push_failing=0)
        self.shell.bus.emit(self.run_id, EventType.GIT_PUSH, self.agent,
                            f"pushed {branch} to {remote}", branch=branch, remote=remote)
        return True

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
