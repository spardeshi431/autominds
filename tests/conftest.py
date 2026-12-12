import os

import pytest

from autominds.db import DB
from autominds.events import EventBus


@pytest.fixture(autouse=True)
def _no_potato_env(monkeypatch):
    """A developer's own POTATO_* variables must never change what the tests do."""
    for name in [n for n in os.environ if n.startswith("POTATO_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "test.db")
    d.migrate()
    yield d
    d.close()


@pytest.fixture
def bus(db, tmp_path):
    return EventBus(db, tmp_path / "runs")


import shutil
import subprocess
from pathlib import Path

from autominds.config import load_config
from autominds.db import DB as _DB
from autominds.db import now_iso
from autominds.workspace.git import Git
from autominds.workspace.shell import Shell
from tests.fakes import FakeLLM

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def make_git_repo(src: Path, dest: Path) -> str:
    """Copy a fixture dir into dest and commit it on `main`. Returns str(dest)."""
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".git"))
    ident = ["-c", "user.name=Fixture", "-c", "user.email=fixture@local"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                 [*ident, "commit", "-q", "-m", "initial"]):
        subprocess.run(["git", *args], cwd=dest, check=True, capture_output=True)
    return str(dest)


@pytest.fixture
def ctx_factory(tmp_path):
    from autominds.events import EventBus
    from autominds.stations.base import RunContext

    made: list[_DB] = []

    def factory(script: dict | None = None, repo: str | None = None) -> RunContext:
        runs, data = tmp_path / "runs", tmp_path / "data"
        runs.mkdir(exist_ok=True)
        data.mkdir(exist_ok=True)
        cfg = load_config(REPO_ROOT / "config")
        cfg.factory.data_dir = data
        cfg.factory.runs_dir = runs
        run_id = "run-test"
        db = _DB(tmp_path / "ctx.db")
        db.migrate()
        made.append(db)
        db.insert("runs", id=run_id, created_at=now_iso(), status="running")
        bus = EventBus(db, runs)
        shell = Shell(db, bus, cfg.factory.deny_patterns)
        workdir = runs / run_id / "repo"
        git = Git(shell, run_id, workdir)
        ctx = RunContext(
            run_id=run_id, cfg=cfg, db=db, bus=bus, shell=shell, git=git,
            llm=FakeLLM(script or {}), workdir=workdir, art_dir=runs / run_id / "artifacts",
        )
        if repo:
            url = make_git_repo(FIXTURES / repo, tmp_path / f"src-{repo}")
            git.clone(url)
        return ctx

    yield factory
    for d in made:
        d.close()


from tests.orch_helpers import orch_env  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _tests_never_hold_a_sleep_lock(monkeypatch):
    """CLI tests start servers; they must not take the real systemd sleep/lid lock."""
    monkeypatch.setenv("AUTOMINDS_ALLOW_SLEEP", "1")
