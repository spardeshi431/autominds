import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from autominds.app import create_app
from autominds.config import load_config
from autominds.workspace import gitread
from tests.conftest import REPO_ROOT

RUN = "r-repo"
T = "2026-12-12T09:00:0{}+00:00"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                           *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, name, text, msg):
    p = repo / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text if isinstance(text, bytes) else text.encode())
    git(repo, "add", "-A")
    git(repo, "commit", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def client(tmp_path):
    cfg = load_config(REPO_ROOT / "config")
    cfg.factory.data_dir, cfg.factory.runs_dir = tmp_path / "data", tmp_path / "runs"
    app = create_app(cfg, recover=False)
    db = app.state.db
    repo = cfg.factory.runs_dir / RUN / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-b", "main")
    start = commit(repo, "app.py", "print('a')\n", "init")
    commit(repo, "README.md", "hello\n", "readme")
    start = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-b", "autominds/task-1")
    commit(repo, "src/lib.py", "x = 1\ny = 2\n", "t1")
    commit(repo, "logo.bin", b"\x00\x01\x02", "bin")
    t1_tip = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "main")
    git(repo, "merge", "--no-ff", "autominds/task-1", "-m", "merge task-1")
    merged = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-b", "autominds/task-2")
    commit(repo, "app.py", "print('a')\nprint('b')\n", "t2")
    t2_tip = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "main")
    db.insert("runs", id=RUN, created_at=T.format(0), status="running", problem="p", target_branch="main")
    db.insert("tasks", run_id=RUN, id=1, title="One", status="merged", branch="autominds/task-1",
              merged_sha=merged, head_sha=merged)
    db.insert("tasks", run_id=RUN, id=2, title="Two", status="reviewed", branch="autominds/task-2",
              base_sha="main", head_sha=t2_tip)
    art = cfg.factory.runs_dir / RUN / "artifacts"
    art.mkdir()
    (art / "start.json").write_text(json.dumps({"sha": start, "branch": "main"}))
    db.insert("artifacts", run_id=RUN, name="start.json", path=str(art / "start.json"), kind="json",
              updated_at=T.format(1))
    db.insert("stations", run_id=RUN, name="scout", status="done", started_at=T.format(1), ended_at=T.format(3))
    db.insert("stations", run_id=RUN, name="plan", status="done", started_at=T.format(4), ended_at=T.format(5))
    db.insert("stations", run_id=RUN, name="qa", status="skipped", started_at=T.format(6), ended_at=T.format(6))
    for ts, name in ((T.format(2), "start.json"), (T.format(2), "start.json"), (T.format(4), "plan.json")):
        db.insert("events", run_id=RUN, ts=ts, actor="system", type="artifact.written", summary="w",
                  payload_json=json.dumps({"name": name}))
    with TestClient(app) as c:
        c.shas = dict(start=start, merged=merged, t1=t1_tip, t2=t2_tip)
        c.repo = repo
        yield c


def url(p):
    return f"/api/runs/{RUN}/repo/{p}"


def test_refs(client):
    refs = {r["name"]: r for r in client.get(url("refs")).json()}
    assert refs["start"]["sha"] == client.shas["start"]
    assert refs["main"]["kind"] == "target"
    assert refs["autominds/task-1"]["task_id"] == 1 and refs["autominds/task-1"]["title"] == "One"
    assert refs["autominds/task-2"]["sha"] == client.shas["t2"]
    assert refs[client.shas["merged"]]["kind"] == "commit"


def test_tree_and_file(client):
    tree = client.get(url("tree"), params={"ref": "main"}).json()
    assert {e["path"] for e in tree["entries"]} == {"app.py", "README.md", "src/lib.py", "logo.bin"}
    assert not tree["truncated"]
    old = client.get(url("tree"), params={"ref": "start"}).json()
    assert {e["path"] for e in old["entries"]} == {"app.py", "README.md"}
    f = client.get(url("file"), params={"ref": "autominds/task-2", "path": "app.py"}).json()
    assert f["text"] == "print('a')\nprint('b')\n" and not f["binary"] and f["size"] == 22
    by_sha = client.get(url("file"), params={"ref": client.shas["start"], "path": "app.py"}).json()
    assert by_sha["text"] == "print('a')\n"


def test_binary_and_missing(client):
    f = client.get(url("file"), params={"ref": "main", "path": "logo.bin"}).json()
    assert f["binary"] is True and f["text"] is None
    assert client.get(url("file"), params={"ref": "main", "path": "nope.txt"}).status_code == 404
    assert client.get(url("file"), params={"ref": "start", "path": "src/lib.py"}).status_code == 404


@pytest.mark.parametrize("ref", ["--output=x", "HEAD~1", "-p", "../x", "HEAD", "main~1", "master", "",
                                 "refs/heads/main", "autominds/task-9", "a" * 40])
def test_injection_refs_rejected(client, ref):
    assert client.get(url("tree"), params={"ref": ref}).status_code == 422
    assert client.get(url("file"), params={"ref": ref, "path": "app.py"}).status_code == 422
    assert client.get(url("compare"), params={"base": ref, "head": "main"}).status_code == 422
    assert client.get(url("compare"), params={"base": "main", "head": ref}).status_code == 422
    assert not (client.repo.parent / "x").exists()


@pytest.mark.parametrize("path", ["../app.py", "/etc/passwd", "--help", "src", "src/", ":(glob)*.py", "*.py", "./app.py"])
def test_paths_outside_tree_rejected(client, path):
    assert client.get(url("file"), params={"ref": "main", "path": path}).status_code == 404
    assert client.get(url("compare"), params={"base": "start", "head": "main", "path": path}).status_code == 404


def test_compare_files_and_diff(client):
    c = client.get(url("compare"), params={"base": "start", "head": client.shas["merged"]}).json()
    files = {f["path"]: f for f in c["files"]}
    assert files["src/lib.py"] == {"path": "src/lib.py", "status": "A", "additions": 2, "deletions": 0}
    assert files["logo.bin"]["additions"] is None and files["logo.bin"]["deletions"] is None
    assert c["diff"] is None
    m = client.get(url("compare"), params={"base": "main", "head": "autominds/task-2"}).json()
    assert m["files"] == [{"path": "app.py", "status": "M", "additions": 1, "deletions": 0}]
    d = client.get(url("compare"), params={"base": "main", "head": "autominds/task-2", "path": "app.py"}).json()
    assert "+print('b')" in d["diff"] and "\x1b" not in d["diff"] and not d["diff_truncated"]


def test_truncation_flags(client, monkeypatch):
    monkeypatch.setattr(gitread, "TREE_MAX", 1)
    monkeypatch.setattr(gitread, "FILE_MAX", 5)
    monkeypatch.setattr(gitread, "DIFF_MAX", 20)
    tree = client.get(url("tree"), params={"ref": "main"}).json()
    assert tree["truncated"] and len(tree["entries"]) == 1
    f = client.get(url("file"), params={"ref": "main", "path": "README.md"}).json()
    assert f["truncated"] and f["text"] == "hello"
    c = client.get(url("compare"), params={"base": "start", "head": "main"}).json()
    assert c["truncated"] and len(c["files"]) == 1
    d = client.get(url("compare"), params={"base": "main", "head": "autominds/task-2", "path": "app.py"}).json()
    assert d["diff_truncated"] and len(d["diff"]) <= 20


def test_unknown_run_and_no_repo(client):
    assert client.get("/api/runs/zzz/repo/refs").status_code == 404
    client.app.state.db.insert("runs", id="r-empty", created_at=T.format(0), status="running", problem="p")
    assert client.get("/api/runs/r-empty/repo/refs").status_code == 404


def test_stages(client):
    s = client.get(f"/api/runs/{RUN}/stages").json()
    st = {x["name"]: x for x in s["stations"]}
    assert [x["name"] for x in s["stations"]] == ["scout", "plan", "qa"]
    assert st["scout"]["artifacts"] == ["start.json"] and st["plan"]["artifacts"] == ["plan.json"]
    assert st["qa"]["status"] == "skipped" and st["qa"]["artifacts"] == []
    t1, t2 = s["tasks"]
    assert t1["head_sha"] == client.shas["merged"]
    assert t1["base_sha"] == client.shas["start"]
    assert {f["path"] for f in t1["files"]} == {"src/lib.py", "logo.bin"}
    assert t2["head_sha"] == client.shas["t2"] and t2["base_sha"] == git(client.repo, "rev-parse", "main")
    assert t2["files"] == [{"path": "app.py", "status": "M", "additions": 1, "deletions": 0}]


def test_a_task_with_nothing_to_merge_starts_at_its_recorded_base(client):
    """The no-op task records the target head as `merged_sha`; that commit's first parent
    belongs to an earlier task, so its files must not be listed as this task's."""
    merged = client.shas["merged"]
    app_db = client.app.state.db
    app_db.insert("tasks", run_id=RUN, id=3, title="Noop", status="merged", base_sha=merged,
                  head_sha=merged, merged_sha=merged, branch="autominds/task-3")
    t3 = client.get(f"/api/runs/{RUN}/stages").json()["tasks"][2]
    assert t3["base_sha"] == merged and t3["files"] == []
    task = app_db.one("SELECT * FROM tasks WHERE run_id=? AND id=3", (RUN,))
    assert gitread.task_base(client.repo, "main", dict(task)) == merged
    # an older row without a recorded base still falls back to the merge's first parent
    assert gitread.task_base(client.repo, "main", {"merged_sha": merged}) == client.shas["start"]
    refs = {r["sha"]: r for r in client.get(url("refs")).json() if r["kind"] == "commit"}
    assert merged in refs and refs[merged]["label"].startswith("After Task 1")


def test_gitread_run_errors_and_caps(client):
    with pytest.raises(gitread.GitReadError):
        gitread.run(client.repo, ["rev-parse", "--verify", "nope"])
    out, trunc = gitread.run(client.repo, ["log", "--format=%H"], max_bytes=10)
    assert trunc and len(out) == 10


def test_compare_accepts_every_sha_stages_hands_out(client):
    s = client.get(f"/api/runs/{RUN}/stages").json()
    for t in s["tasks"]:
        r = client.get(url("compare"), params={"base": t["base_sha"], "head": t["head_sha"]})
        assert r.status_code == 200, r.text
        assert {f["path"] for f in r.json()["files"]} == {f["path"] for f in t["files"]} != set()


@pytest.mark.parametrize("ref", ["@{-1}", "refs/../x", "@", "HEAD^", "main^{commit}", "autominds/*"])
def test_more_injection_refs(client, ref):
    assert client.get(url("tree"), params={"ref": ref}).status_code == 422


def test_short_sha_rejected(client):
    assert client.get(url("tree"), params={"ref": client.shas["start"][:7]}).status_code == 422


def test_artifacts_attributed_by_station_not_time(client):
    db = client.app.state.db
    # overlapping windows: only the payload station decides; a running station has no end
    db.insert("stations", run_id=RUN, name="spec", status="running", started_at=T.format(7))
    db.insert("stations", run_id=RUN, name="analyst", status="done", started_at=T.format(7), ended_at=T.format(9))
    for sec, name, st in ((8, "a.json", "analyst"), (8, "b.json", "spec"), (9, "late.json", "other")):
        db.insert("events", run_id=RUN, ts=T.format(sec), actor="system", type="artifact.written", summary="w",
                  payload_json=json.dumps({"name": name, "station": st}))
    st = {x["name"]: x["artifacts"] for x in client.get(f"/api/runs/{RUN}/stages").json()["stations"]}
    assert st["analyst"] == ["a.json"] and st["spec"] == ["b.json"]
    assert "late.json" not in sum(st.values(), [])


def test_git_timeout_is_a_504(client, monkeypatch):
    import sys, time
    real = gitread.subprocess.Popen
    monkeypatch.setattr(gitread.subprocess, "Popen", lambda cmd, **kw: real(
        [sys.executable, "-c", "import time; time.sleep(30)"], **{k: v for k, v in kw.items() if k != "env"}))
    orig = gitread.run_bytes
    monkeypatch.setattr(gitread, "run_bytes", lambda repo, args, timeout=10, max_bytes=1_000_000: orig(repo, args, 0.2, max_bytes))
    t0 = time.time()
    r = client.get(url("tree"), params={"ref": "main"})
    assert r.status_code == 504 and time.time() - t0 < 5


def test_git_env_is_isolated_from_user_config():
    assert gitread._ENV["GIT_CONFIG_NOSYSTEM"] == "1" and gitread._ENV["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert gitread.run.__defaults__[0] == 10
