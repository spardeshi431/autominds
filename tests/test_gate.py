import sys
from types import SimpleNamespace

import pytest

from autominds.artifacts import AcceptanceCriterion, ContractItem, PlanTask, Spec
from autominds.stations.gate import run_gate
from autominds.workspace.detect import Commands
from autominds.workspace.git import Git
from autominds.workspace.testparse import clear_reports, parse_test_output

TEST_CMD = f"{sys.executable} -m pytest -q --junitxml=.autominds/junit.xml"


def _commands(**kw):
    return Commands(**{"stack": "python", "test": TEST_CMD, "test_report": ".autominds/junit.xml", **kw})


def _task(**kw):
    base = dict(id=1, title="t", kind="feature", goal="g", acceptance=["AC-1"], contract_items=[],
                files=[], tests_to_add=["t"])
    return PlanTask(**{**base, **kw})


@pytest.fixture
def gate_env(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    ctx.git.exclude([".autominds/", "__pycache__/", ".pytest_cache/"])
    cmds = _commands()
    clear_reports(ctx.workdir, cmds.test_report)
    r = ctx.shell.run(ctx.run_id, "gate", cmds.test, ctx.workdir)
    baseline = parse_test_output(r.output, r.exit_code, repo=ctx.workdir, report_glob=cmds.test_report)
    spec = Spec(summary="s", acceptance=[AcceptanceCriterion(id="AC-1", text="a")],
                contract=[ContractItem(id="C-1", kind="symbol", value="divide")])
    env = SimpleNamespace(ctx=ctx, repo=ctx.workdir, commands=cmds, baseline=baseline, before=baseline,
                          spec=spec, base=ctx.git.head_sha(),
                          git=Git(ctx.shell, ctx.run_id, ctx.workdir, agent="gate"))

    def gate(task=None, **over):
        kw = dict(commands=env.commands, before=env.before, baseline=env.baseline)
        kw.update(over)
        return run_gate(ctx, task or _task(), env.spec, base_ref=env.base, **kw)

    env.gate = gate
    return env


def _add_mul(env, with_test=True):
    (env.repo / "calc" / "ops.py").write_text("def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n")
    if with_test:
        t = env.repo / "tests" / "test_mul.py"
        t.write_text("from calc.ops import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n")


def test_gate_passes_good_change(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate()
    assert r.passed, r.reasons
    assert r.tests_added == 1 and r.new_failures == []
    assert gate_env.ctx.db.one("SELECT phase FROM test_runs WHERE run_id='run-test'")["phase"] == "gate"
    assert (gate_env.ctx.art_dir / "gate_1.json").exists()


def test_gate_fails_on_new_failure(gate_env):
    (gate_env.repo / "calc" / "ops.py").write_text("def add(a, b):\n    return a - b - 1\n")
    r = gate_env.gate()
    assert not r.passed
    assert "tests.test_calc::test_add_ints" in r.new_failures
    assert "tests.test_calc::test_add_ints" in r.failure_text


def test_gate_ignores_baseline_failures(gate_env):
    (gate_env.repo / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add_ints():\n    assert add(1, 2) == 4\n")
    gate_env.git.stage_all()
    gate_env.git._must('commit -m "failing base"')
    gate_env.base = gate_env.git.head_sha()
    clear_reports(gate_env.repo, gate_env.commands.test_report)
    r0 = gate_env.ctx.shell.run("run-test", "gate", gate_env.commands.test, gate_env.repo)
    base = parse_test_output(r0.output, r0.exit_code, repo=gate_env.repo,
                             report_glob=gate_env.commands.test_report)
    assert base.failing
    _add_mul(gate_env)
    r = gate_env.gate(before=base, baseline=base)
    assert r.new_failures == []
    assert not any("new test failures" in x for x in r.reasons)


def test_gate_fails_on_deleted_test(gate_env):
    (gate_env.repo / "tests" / "test_calc.py").unlink()
    r = gate_env.gate()
    assert not r.passed and any("deleted" in x for x in r.reasons)
    assert r.test_changes.deleted == ["tests/test_calc.py"]


def test_gate_fails_on_added_skip(gate_env):
    t = gate_env.repo / "tests" / "test_calc.py"
    t.write_text("import pytest\n" + t.read_text().replace("def test_add_negative",
                                                          "@pytest.mark.skip\ndef test_add_negative"))
    r = gate_env.gate()
    assert not r.passed and any("skip" in x for x in r.reasons)


def test_gate_fails_on_missing_contract(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(_task(contract_items=["C-1"]))
    assert not r.passed and r.contract_missing == ["C-1"]
    # a contract item not assigned to this task is ignored
    assert gate_env.gate(_task(contract_items=[])).contract_missing == []


def test_gate_requires_new_tests_for_feature(gate_env):
    _add_mul(gate_env, with_test=False)
    r = gate_env.gate()
    assert not r.passed and any("no new tests" in x for x in r.reasons)
    assert gate_env.gate(_task(kind="deploy")).passed


def test_gate_lists_modified_existing_tests_without_failing(gate_env):
    _add_mul(gate_env)
    t = gate_env.repo / "tests" / "test_calc.py"
    t.write_text(t.read_text().replace("== 3", "== 3, 'sum'"))
    r = gate_env.gate()
    assert r.test_changes.modified_existing == ["tests/test_calc.py"]
    assert r.passed, r.reasons


def test_gate_reports_test_timeout(gate_env):
    gate_env.ctx.cfg.factory.limits.command_timeout_s = 1
    r = gate_env.gate(commands=_commands(test="sleep 30"))
    assert not r.passed and "test command timed out" in r.reasons
    assert r.tests is None


def test_gate_no_test_command(gate_env):
    r = gate_env.gate(commands=_commands(test=None))
    assert not r.passed and "there is no test command" in r.reasons


def test_secret_scan(gate_env):
    _add_mul(gate_env)
    (gate_env.repo / "conf.txt").write_text("key=" + "AKIA" + "ABCDEFGHIJKLMNOP\n")
    r = gate_env.gate()
    assert not r.passed and r.secrets == ["conf.txt: AWS access key"]
    assert "ABCDEFGHIJKLMNOP" not in " ".join(r.reasons)


def test_diff_size_ignores_lock_files_and_caps(gate_env):
    _add_mul(gate_env)
    (gate_env.repo / "uv.lock").write_text("x\n" * 5000)
    assert gate_env.gate().passed
    gate_env.ctx.cfg.factory.limits.max_diff_lines = 5
    r = gate_env.gate()
    assert not r.passed and any("diff too large" in x for x in r.reasons)


def test_build_failure_fails_but_lint_failure_does_not(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(commands=_commands(lint="false"))
    assert r.passed and r.lint_ok is False
    r = gate_env.gate(commands=_commands(build="false"))
    assert not r.passed and "the build failed" in r.reasons and r.build_ok is False


def test_install_runs_only_when_manifest_changed(gate_env):
    _add_mul(gate_env)
    cmds = _commands(install="touch installed.flag")
    gate_env.gate(commands=cmds)
    assert not (gate_env.repo / "installed.flag").exists()
    (gate_env.repo / "requirements.txt").write_text("pytest\nnew-dep\n")
    gate_env.gate(commands=cmds)
    assert (gate_env.repo / "installed.flag").exists()
