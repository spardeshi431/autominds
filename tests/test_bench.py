import shutil
import sys
import time
from types import SimpleNamespace

import yaml

from autominds.bench import load_problem, parse_hidden, run_problem
from tests.conftest import FIXTURES, REPO_ROOT
from tests.orch_helpers import APPROVE, MUL, SUB, _plan, _spec, _task

NEG = {"calc/neg.py": "def neg(a):\n    return -a\n",
       "tests/test_neg.py": "from calc.neg import neg\n\n\ndef test_neg():\n    assert neg(2) == -2\n"}
HIDDEN = "from calc.mul import mul\n\n\ndef test_hidden_mul():\n    assert mul(2, 3) == 6\n"


def _problem_dir(tmp_path, with_cr=True, needs_deploy=False):
    pdir = tmp_path / "prob"
    shutil.copytree(FIXTURES / "pyrepo", pdir / "repo", ignore=shutil.ignore_patterns("__pycache__"))
    (pdir / "hidden_tests").mkdir(parents=True)
    (pdir / "hidden_tests" / "test_hidden.py").write_text(HIDDEN)
    (pdir / "problem.md").write_text("Add a mul function to calc.\n")
    meta = {"name": "tiny-calc", "repo_dir": "repo", "problem_file": "problem.md",
            "change_request_file": None, "change_request_after_min": None, "time_budget_min": 60,
            "hidden_tests_dir": "hidden_tests", "hidden_copy_to": "hidden_tests",
            "hidden_cmd": f"{sys.executable} -m pytest -q hidden_tests", "needs_deploy": needs_deploy}
    if with_cr:
        (pdir / "change_request.md").write_text("Also add sub.\n")
        meta.update(change_request_file="change_request.md", change_request_after_min=0.01)
    (pdir / "problem.yaml").write_text(yaml.safe_dump(meta))
    return pdir


def _state(env):
    return SimpleNamespace(cfg=env.cfg, db=env.db, bus=env.bus, orchestrator=env.orch)


def test_bench_runs_problem_with_fakes(orch_env):
    env = orch_env
    plan1, plan2 = _plan(_task(1), _task(2, deps=[1])), _plan(
        _task(1), _task(2, deps=[1]), _task(3, deps=[1], files=(), new_files=("calc/sub.py",)))
    env.llm.script.update({"scout": ["ctx"], "analyst": [_spec(plan1), _spec(plan2)],
                           "planner": [plan1, plan2], "reviewer": [APPROVE] * 3})
    env.hands.script.update({(1, 0): MUL, (2, 0): NEG, (3, 0): SUB})
    real = env.hands.run

    def run(brief, *a, **kw):  # hold task 1 until the bench timer has injected the CR
        if brief.task_id == 1:
            deadline = time.monotonic() + 15
            while (not env.db.query("SELECT 1 FROM change_requests")
                   and time.monotonic() < deadline):
                time.sleep(0.02)
        return real(brief, *a, **kw)

    env.hands.run = run
    problem = load_problem(_problem_dir(env.tmp))
    result = run_problem(_state(env), problem, "p1")

    assert result.status == "done"
    assert (result.hidden_passed, result.hidden_total) == (1, 1)
    row = env.db.one("SELECT * FROM bench_results WHERE run_id=?", (result.run_id,))
    assert (row["problem"], row["profile"], row["hidden_passed"], row["hidden_total"]) == (
        "tiny-calc", "p1", 1, 1)
    cr = env.db.one("SELECT * FROM change_requests WHERE run_id=?", (result.run_id,))
    assert cr["status"] == "applied" and cr["source"] == "adapter" and "sub" in cr["text"]
    tr = env.db.one("SELECT * FROM test_runs WHERE run_id=? AND phase='hidden'", (result.run_id,))
    assert tr["task_id"] is None and (tr["passed"], tr["total"]) == (1, 1)
    run_row = env.db.one("SELECT * FROM runs WHERE id=?", (result.run_id,))
    assert run_row["checkpoint_at"] is None and run_row["freeze_at"] == "11:01"  # 10:00:xx + 60 min, rounded up
    assert (env.cfg.factory.runs_dir / "bench-src").is_dir()


def test_bench_tokens_and_cost_sum_the_runs_llm_calls(orch_env):
    env = orch_env
    plan = _plan(_task(1))
    env.llm.script.update({"scout": ["ctx"], "analyst": [_spec(plan)], "planner": [plan],
                           "reviewer": [APPROVE]})
    env.hands.script.update({(1, 0): MUL})
    real = env.hands.run

    def run(brief, *a, **kw):  # the run's llm_calls: two known rows (plus another run's, ignored)
        rid = env.db.one("SELECT id FROM runs ORDER BY created_at DESC LIMIT 1")["id"]
        for run_id, p, c, cost in ((rid, 100, 20, 0.25), (rid, 5, 7, 0.5), ("other", 999, 999, 9.0)):
            env.db.insert("llm_calls", run_id=run_id, prompt_tokens=p, completion_tokens=c,
                          cost_usd=cost)
        return real(brief, *a, **kw)

    env.hands.run = run
    result = run_problem(_state(env), load_problem(_problem_dir(env.tmp, with_cr=False)))
    assert result.tokens == 132 and result.cost_usd == 0.75
    row = env.db.one("SELECT * FROM bench_results WHERE run_id=?", (result.run_id,))
    assert row["tokens"] == 132 and row["cost_usd"] == 0.75


def test_bench_copy_ignores_build_dirs_only_at_the_root(tmp_path):
    from autominds.bench import _prepare_repo
    pdir = _problem_dir(tmp_path)
    repo = pdir / "repo"
    (repo / "src/main/java/x/build").mkdir(parents=True)
    (repo / "src/main/java/x/build/Foo.java").write_text("class Foo {}")
    (repo / "target").mkdir()
    (repo / "target/out.class").write_text("x")
    (tmp_path / "base").mkdir()
    remote, _ = _prepare_repo(load_problem(pdir), tmp_path / "base")
    work = tmp_path / "base" / "work"
    assert (work / "src/main/java/x/build/Foo.java").is_file()
    assert not (work / "target").exists() and remote.is_dir()


def test_bench_problem_without_change_request(orch_env):
    env = orch_env
    env.cfg.factory.await_change_requests = True  # nothing late will come: no wait after the report
    plan = _plan(_task(1))
    env.llm.script.update({"scout": ["ctx"], "analyst": [_spec(plan)], "planner": [plan],
                           "reviewer": [APPROVE]})
    env.hands.script.update({(1, 0): MUL})
    problem = load_problem(_problem_dir(env.tmp, with_cr=False))
    assert problem.change_request_file is None and problem.change_request_after_min is None
    result = run_problem(_state(env), problem)
    assert (result.status, result.hidden_passed, result.hidden_total) == ("done", 1, 1)
    assert result.profile == "default"
    assert env.db.query("SELECT 1 FROM change_requests") == []
    assert env.cfg.factory.await_change_requests is True  # restored for the next problem


def test_bench_needs_deploy_without_healthy_deploy_scores_zero(orch_env):
    env = orch_env
    plan = _plan(_task(1))
    env.llm.script.update({"scout": ["ctx"], "analyst": [_spec(plan)], "planner": [plan],
                           "reviewer": [APPROVE]})
    env.hands.script.update({(1, 0): MUL})
    problem = load_problem(_problem_dir(env.tmp, with_cr=False, needs_deploy=True))
    result = run_problem(_state(env), problem)
    assert (result.hidden_passed, result.hidden_total) == (0, 1)
    assert env.db.query("SELECT 1 FROM events WHERE run_id=? AND summary LIKE '%unhealthy%'",
                        (result.run_id,))


def test_load_problem_resolves_paths_and_accepts_null_cr(tmp_path):
    probs = REPO_ROOT / "bench" / "problems"
    py = load_problem(probs / "py-todo-api")
    assert py.repo_dir == (probs / "py-todo-api" / "repo").resolve()
    assert py.change_request_file.name == "change_request.md" and py.change_request_after_min == 20
    assert load_problem(probs / "java-inventory").change_request_after_min == 25
    assert load_problem(probs / "greenfield-shortener").needs_deploy is True
    (tmp_path / "problem.yaml").write_text(
        "name: no-cr\nrepo_dir: repo\nproblem_file: problem.md\nchange_request_file: null\n"
        "change_request_after_min: null\ntime_budget_min: 10\nhidden_tests_dir: hidden\n"
        "hidden_copy_to: hidden\nhidden_cmd: 'true'\n")
    no_cr = load_problem(tmp_path)
    assert no_cr.change_request_file is None and no_cr.change_request_after_min is None


def test_every_bench_problem_loads():
    for d in sorted((REPO_ROOT / "bench" / "problems").iterdir()):
        p = load_problem(d)
        assert p.repo_dir.is_dir() and p.problem_file.is_file() and p.hidden_tests_dir.is_dir(), d
        assert (p.change_request_file is None) == (p.change_request_after_min is None), d
        assert p.change_request_file is None or p.change_request_file.is_file(), d


def test_parse_hidden_reads_surefire_reports(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    rep = tmp_path / "target" / "surefire-reports"
    rep.mkdir(parents=True)
    (rep / "TEST-x.xml").write_text(
        '<testsuite tests="2" failures="1" errors="0" skipped="0">'
        '<testcase classname="a.B" name="ok"/><testcase classname="a.B" name="bad">'
        '<failure message="x"/></testcase></testsuite>')
    assert parse_hidden(tmp_path, "", 1) == (1, 2)


def _cli_env(tmp_path, monkeypatch):
    conf = tmp_path / "conf"
    shutil.copytree(REPO_ROOT / "config", conf)
    f = conf / "factory.yaml"
    f.write_text(f.read_text().replace("data_dir: data", f"data_dir: {tmp_path / 'data'}", 1)
                 .replace("runs_dir: runs", f"runs_dir: {tmp_path / 'runs'}", 1))
    monkeypatch.setenv("AUTOMINDS_CONFIG", str(conf))
    monkeypatch.chdir(tmp_path)
    return tmp_path / "data"


def test_cli_bench_lock_held_exits_3(tmp_path, monkeypatch):
    import os

    from typer.testing import CliRunner

    from autominds.app import acquire_instance_lock
    from autominds.cli import app as cli
    data = _cli_env(tmp_path, monkeypatch)
    _problem_dir(tmp_path)
    held = acquire_instance_lock(data)
    res = CliRunner().invoke(cli, ["bench", "--problems", "prob"])
    os.close(held)
    assert res.exit_code == 3 and "another AutoMinds process" in res.output


def test_cli_bench_prints_row_and_profile(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from autominds import bench as bench_mod
    from autominds import cli
    _cli_env(tmp_path, monkeypatch)
    _problem_dir(tmp_path)
    seen = {}

    def fake_run(state, problem, profile):
        seen["profile"], seen["models"] = profile, state.cfg.models
        return bench_mod.BenchResult(problem=problem.name, profile=profile, run_id="r", status="done",
                                     hidden_passed=1, hidden_total=2, tokens=1234, cost_usd=0.5,
                                     duration_s=90)

    monkeypatch.setattr(bench_mod, "run_problem", fake_run)
    alt = tmp_path / "alt.yaml"
    alt.write_text((tmp_path / "conf" / "models.yaml").read_text())
    res = CliRunner().invoke(cli.app, ["bench", "--problems", "prob", "--profile", "cheap",
                                       "--models", str(alt), "--port", "18766"])
    assert res.exit_code == 0, res.output
    assert seen["profile"] == "cheap"
    assert "tiny-calc" in res.output and "1/2" in res.output and "1234" in res.output
    assert "1.5" in res.output


def test_cli_bench_accepts_an_absolute_problem_glob(tmp_path, monkeypatch):
    """A bench lane in its own worktree points at the problems of the main checkout."""
    from typer.testing import CliRunner

    from autominds import bench as bench_mod
    from autominds import cli
    _cli_env(tmp_path, monkeypatch)
    _problem_dir(tmp_path)
    seen = []

    def fake_run(state, problem, profile):
        seen.append(problem.name)
        return bench_mod.BenchResult(problem=problem.name, profile=profile, run_id="r", status="done",
                                     hidden_passed=1, hidden_total=1, tokens=1, cost_usd=0,
                                     duration_s=1)

    monkeypatch.setattr(bench_mod, "run_problem", fake_run)
    res = CliRunner().invoke(cli.app, ["bench", "--problems", str(tmp_path / "pro*"),
                                       "--port", "18767"])
    assert res.exit_code == 0, res.output
    assert seen == ["tiny-calc"]


def test_bench_cr_timer_logs_when_the_run_has_ended(orch_env):
    from autominds.bench import _inject_change_request
    env = orch_env
    rid = env.orch.create_run("p", None)
    env.db.update("runs", {"id": rid}, status="done")
    _inject_change_request(_state(env), rid, "too late")
    assert env.db.query("SELECT 1 FROM change_requests") == []
    notes = [e["summary"] for e in env.db.query(
        "SELECT summary FROM events WHERE run_id=? AND type='decision'", (rid,))]
    assert any("change request not injected" in n and "done" in n for n in notes), notes


def _fake_bench_result(problem, profile):
    from autominds import bench as bench_mod
    return bench_mod.BenchResult(problem=problem.name, profile=profile, run_id="r", status="done",
                                 hidden_passed=1, hidden_total=1, tokens=1, cost_usd=0.0,
                                 duration_s=1)


def test_cli_bench_never_posts_status_or_polls_intake(tmp_path, monkeypatch):
    """B7: a rehearsal must not post to the organizers' status URL nor take their CRs."""
    from typer.testing import CliRunner

    from autominds import bench as bench_mod
    from autominds import cli
    _cli_env(tmp_path, monkeypatch)
    _problem_dir(tmp_path)
    real_load = cli._load

    def load(port=None):
        cfg = real_load(port)
        cfg.status.enabled = True
        cfg.factory.intake_adapters = [{"type": "watch_file", "path": str(tmp_path / "cr.txt")}]
        return cfg

    seen = {}

    def fake_run(state, problem, profile):
        seen.update(status=state.cfg.status.enabled, intake=state.cfg.factory.intake_adapters)
        return _fake_bench_result(problem, profile)

    monkeypatch.setattr(cli, "_load", load)
    monkeypatch.setattr(bench_mod, "run_problem", fake_run)
    res = CliRunner().invoke(cli.app, ["bench", "--problems", "prob", "--port", "18767"])
    assert res.exit_code == 0, res.output
    assert seen == {"status": False, "intake": []}


def test_cli_models_test_uses_only_the_named_model(tmp_path, monkeypatch):
    """B6: `autominds models test KEY` never reports a fallback model's answer as KEY's."""
    from typer.testing import CliRunner

    from autominds import cli
    from autominds.gateway.core import Gateway
    _cli_env(tmp_path, monkeypatch)
    seen = {}

    def chat(self, run_id, agent, task_id, body, **kw):
        seen.update(kw)
        self.db.insert("llm_calls", run_id=run_id, agent=agent, model_key=body["model"],
                       latency_ms=12, prompt_tokens=3, completion_tokens=1, status="ok")
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(Gateway, "chat", chat)
    res = CliRunner().invoke(cli.app, ["models", "test", "qwen3-coder"])
    assert res.exit_code == 0, res.output
    assert seen == {"fallback": False, "retry": False} and "model=qwen3-coder" in res.output


def test_bench_gives_the_run_and_the_hidden_tests_their_own_postgres(orch_env, monkeypatch):
    from autominds import bench, orchestrator
    from autominds.stations import scout
    from autominds.workspace.detect import detect_commands

    env = orch_env
    started, stopped = [], []

    def fake_start(shell, run_id, agent, image, suffix=""):
        started.append(suffix)
        return {"DATABASE_URL": f"postgresql://u:p@127.0.0.1:5999/app{suffix}"}

    def fake_stop(shell, run_id, agent, suffix=""):
        stopped.append(suffix)

    def detect(repo):
        c = detect_commands(repo)
        c.services, c.setup = ["postgres"], 'echo "setup sees $DATABASE_URL"'
        return c

    monkeypatch.setattr(scout, "detect_commands", detect)
    monkeypatch.setattr(scout, "start_postgres", fake_start)
    monkeypatch.setattr(bench, "start_postgres", fake_start)
    monkeypatch.setattr(bench, "stop_postgres", fake_stop)
    monkeypatch.setattr(orchestrator, "stop_postgres", fake_stop)
    plan = _plan(_task(1))
    env.llm.script.update({"scout": ["ctx"], "analyst": [_spec(plan)], "planner": [plan],
                           "reviewer": [APPROVE]})
    env.hands.script.update({(1, 0): MUL})
    pdir = _problem_dir(env.tmp, with_cr=False)
    (pdir / "hidden_tests" / "test_db.py").write_text(
        "import os\n\n\ndef test_db():\n"
        "    assert os.environ['DATABASE_URL'].endswith('/app-eval')\n")
    result = run_problem(_state(env), load_problem(pdir))

    assert (result.hidden_passed, result.hidden_total) == (2, 2)
    assert started == ["", "-eval"]  # the run's, then the hidden tests' own
    assert stopped[0] == "" and set(stopped) == {"", "-eval"}
    assert env.hands.calls[0]["brief"].env["DATABASE_URL"].endswith("/app")
    setups = [r["output_tail"] for r in env.db.query(
        "SELECT output_tail FROM tool_commands WHERE cmd LIKE 'echo \"setup sees%'")]
    assert setups and all("postgresql://u:p@127.0.0.1:5999/app" in o for o in setups)
