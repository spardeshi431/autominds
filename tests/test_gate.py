import sys
import time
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


def test_gate_runs_test_command_without_bytecode(gate_env):
    _add_mul(gate_env)
    gate_env.commands = _commands(test=f"{TEST_CMD}; echo BYTECODE=$PYTHONDONTWRITEBYTECODE")
    gate_env.gate()
    out = gate_env.ctx.db.one("SELECT output_tail FROM tool_commands WHERE run_id='run-test' "
                              "AND cmd LIKE '%BYTECODE=%'")["output_tail"]
    assert "BYTECODE=1" in out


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
    reason = next(x for x in r.reasons if x.startswith("tests skipped"))
    # the developer is told what to do, and that the skip really happened
    assert "1 test was skipped when the tests ran" in reason
    assert "Remove the skip calls you added" in reason


def test_gate_accepts_a_conditional_skip_that_did_not_fire(gate_env):
    """A skip guarded by a condition that is false here: every test ran, so the gate trusts the run."""
    _add_mul(gate_env, with_test=False)
    (gate_env.repo / "tests" / "test_mul.py").write_text(
        "import shutil\nimport pytest\nfrom calc.ops import mul\n\n\n"
        "def test_mul():\n"
        "    if shutil.which('sh') is None:\n"
        "        pytest.skip('no shell')\n"
        "    assert mul(2, 3) == 6\n")
    r = gate_env.gate()
    assert r.passed, r.reasons
    assert r.test_changes.skipped_added == ["tests/test_mul.py: pytest.skip(", "tests/test_mul.py: .skip("]
    assert r.tests.skipped == 0


def test_gate_falls_back_to_the_text_when_skips_cannot_be_counted(gate_env):
    """No parser understands this output, so the gate cannot tell whether the added skip ran."""
    _add_mul(gate_env, with_test=False)
    (gate_env.repo / "tests" / "test_mul.py").write_text(
        "import pytest\nfrom calc.ops import mul\n\n\n"
        "def test_mul():\n    if False:\n        pytest.skip('never')\n    assert mul(2, 3) == 6\n")
    gate_env.commands = _commands(test=f"{TEST_CMD} >/dev/null; echo done", test_report=None)
    r = gate_env.gate()
    assert r.tests.parsed_from == "exit_code"
    reason = next(x for x in r.reasons if x.startswith("tests skipped"))
    assert "tests/test_mul.py: pytest.skip(" in reason
    assert "Remove the skip calls you added" in reason


def test_failure_text_leaves_out_the_passing_test_log(gate_env):
    """When every test passed, the test log is noise that reads as 'all good' to the developer."""
    _add_mul(gate_env)
    r = gate_env.gate(_task(contract_items=["C-1"]))
    assert not r.passed and r.tests.failed == 0
    assert "Test output" not in r.failure_text
    assert r.failure_text.startswith("contract items missing: C-1")


def test_failure_text_keeps_the_test_log_when_tests_fail(gate_env):
    (gate_env.repo / "calc" / "ops.py").write_text("def add(a, b):\n    return a - b - 1\n")
    r = gate_env.gate()
    assert "Test output (tail):" in r.failure_text


def test_gate_fails_on_missing_contract(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(_task(contract_items=["C-1"]))
    assert not r.passed and r.contract_missing == ["C-1"]
    # the developer sees what is missing, not only its id
    assert "contract items missing: C-1 [symbol] divide" in r.reasons
    # a contract item not assigned to this task is ignored
    assert gate_env.gate(_task(contract_items=[])).contract_missing == []


def test_gate_requires_new_tests_for_feature(gate_env):
    _add_mul(gate_env, with_test=False)
    r = gate_env.gate()
    assert not r.passed and any("no new tests" in x for x in r.reasons)
    assert gate_env.gate(_task(kind="deploy")).passed


def test_gate_accepts_a_task_whose_work_is_already_done(gate_env):
    """Earlier tasks already built and tested this one's contract: nothing to change or add."""
    gate_env.spec = Spec(summary="s", acceptance=[AcceptanceCriterion(id="AC-1", text="a")],
                         contract=[ContractItem(id="C-1", kind="symbol", value="add")])
    r = gate_env.gate(_task(contract_items=["C-1"]))
    assert r.passed and r.diff_lines == 0
    # without contract evidence an empty task still has to add its tests
    assert not gate_env.gate(_task(contract_items=[])).passed


def test_gate_lists_modified_existing_tests_without_failing(gate_env):
    _add_mul(gate_env)
    t = gate_env.repo / "tests" / "test_calc.py"
    t.write_text(t.read_text().replace("== 3", "== 3, 'sum'"))
    r = gate_env.gate()
    assert r.test_changes.modified_existing == ["tests/test_calc.py"]
    assert r.passed, r.reasons


def test_gate_reports_test_timeout(gate_env):
    gate_env.ctx.cfg.factory.limits.command_timeout_s = 1
    t0 = time.monotonic()
    r = gate_env.gate(commands=_commands(test="sleep 30"))
    assert time.monotonic() - t0 < 5
    assert not r.passed and "test command timed out" in r.reasons
    assert r.tests is None
    assert r.reasons == ["test command timed out"]


def test_gate_no_test_command(gate_env):
    r = gate_env.gate(commands=_commands(test=None))
    assert not r.passed and "there is no test command" in r.reasons


def test_secret_scan(gate_env):
    _add_mul(gate_env)
    (gate_env.repo / "conf.txt").write_text("key=" + "AKIA" + "ABCDEFGHIJKLMNOP\n")
    r = gate_env.gate()
    assert not r.passed and r.secrets == ["conf.txt: AWS access key"]
    assert "ABCDEFGHIJKLMNOP" not in " ".join(r.reasons)


@pytest.mark.parametrize("prefix", ["ghp_", "gho_", "ghu_", "ghs_", "ghr_"])
def test_secret_scan_github_token_formats(gate_env, prefix):
    _add_mul(gate_env)
    fake = prefix + "A1b2" * 9  # built at run time: no token-shaped string in the repo
    (gate_env.repo / "conf.txt").write_text(f"token={fake}\n")
    r = gate_env.gate()
    assert not r.passed and r.secrets == ["conf.txt: GitHub token"]
    assert fake not in r.failure_text and fake not in " ".join(r.reasons)


def test_secret_scan_fine_grained_github_token(gate_env):
    _add_mul(gate_env)
    fake = "github_pat_" + "A1b2c3D4e5" * 2 + "_" + "Z9y8x7W6v5" * 6
    (gate_env.repo / "calc" / "settings.py").write_text(f'TOKEN = "{fake}"\n')
    r = gate_env.gate()
    assert not r.passed and r.secrets == ["calc/settings.py: GitHub token"]
    assert fake not in r.failure_text


def test_secret_scan_stored_github_token(gate_env):
    """The connected account's own token, whatever its shape, is caught by exact match; the
    failure text names only a GitHub token."""
    from autominds.github.connection import save_connection
    stored = "t0k-stored-" + "q" * 8  # no known token format: only the exact match finds it
    save_connection(gate_env.ctx.cfg.factory.data_dir, stored, {"login": "me"}, "token", None)
    _add_mul(gate_env)
    (gate_env.repo / "calc" / "leak.py").write_text(f"X = {stored!r}\n")
    r = gate_env.gate()
    assert not r.passed and r.secrets == ["calc/leak.py: GitHub token"]
    assert stored not in r.failure_text and stored not in " ".join(r.reasons)
    events = gate_env.ctx.db.query("SELECT summary, payload_json FROM events")
    assert all(stored not in e["summary"] + (e["payload_json"] or "") for e in events)
    # without the token in the diff the same gate passes
    (gate_env.repo / "calc" / "leak.py").write_text("X = 1\n")
    assert gate_env.gate().passed


def test_diff_size_ignores_lock_files_and_caps(gate_env):
    _add_mul(gate_env)
    (gate_env.repo / "uv.lock").write_text("x\n" * 5000)
    assert gate_env.gate().passed
    gate_env.ctx.cfg.factory.limits.max_diff_lines = 5
    r = gate_env.gate()
    assert not r.passed and any("diff too large" in x for x in r.reasons)


def test_build_failure_fails_but_lint_failure_does_not(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(commands=_commands(lint="echo lint-complaint; false"))
    assert r.passed and r.lint_ok is False
    assert "lint-complaint" in r.lint_output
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


def test_denied_commands_fail_gate_but_still_report(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(commands=_commands(test="sudo true"))
    assert not r.passed and "command denied: test" in r.reasons
    events = gate_env.ctx.db.query("SELECT type FROM events WHERE run_id='run-test'")
    assert any(e["type"] == "gate.result" for e in events)
    assert (gate_env.ctx.art_dir / "gate_1.json").exists()
    r = gate_env.gate(commands=_commands(build="sudo true", lint="sudo true", install="sudo true"))
    assert "command denied: build" in r.reasons and r.lint_ok is None


def test_contract_grep_is_audited(gate_env):
    _add_mul(gate_env)
    gate_env.gate(_task(contract_items=["C-1"]))
    row = gate_env.ctx.db.one(
        "SELECT agent, task_id FROM tool_commands WHERE cmd LIKE '%git grep%'")
    assert row["agent"] == "gate" and row["task_id"] == 1


def test_nonzero_exit_with_zero_failures_fails(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(commands=_commands(test=TEST_CMD + "; exit 3"))
    assert not r.passed
    assert "test command exited 3 with no failing tests reported" in r.reasons


def test_ids_unknown_failures_compared_to_baseline(gate_env):
    _add_mul(gate_env)
    cmds = _commands(test="echo '2 failed, 3 passed in 0.1s'; exit 1", test_report=None)
    base1 = gate_env.baseline.model_copy(update={"failed": 1, "exit_code": 1})
    r = gate_env.gate(commands=cmds, baseline=base1)
    assert "tests failed: 2 failing (baseline 1), ids unknown" in r.reasons
    base2 = gate_env.baseline.model_copy(update={"failed": 2, "exit_code": 1})
    r = gate_env.gate(commands=cmds, baseline=base2)
    assert not any("ids unknown" in x for x in r.reasons)


def test_exit_code_only_parse_fails(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(commands=_commands(test="echo nothing parseable; exit 1", test_report=None))
    assert "tests failed but the failing list is unknown" in r.reasons


def test_missing_file_item_says_it_needs_that_exact_path():
    from autominds.artifacts import ContractItem
    from autominds.stations.gate import _describe
    assert _describe(ContractItem(id="C-6", kind="file", value="Makefile")) == \
        "C-6 [file] Makefile (no file at exactly this path)"
    assert _describe(ContractItem(id="C-1", kind="symbol", value="divide")) == "C-1 [symbol] divide"


def test_type_check_failure_fails_with_its_output(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(commands=_commands(typecheck="echo 'src/a.ts(3,1): error TS2322'; false"))
    assert not r.passed and "the type check failed" in r.reasons and r.typecheck_ok is False
    assert "Type check output (tail):" in r.failure_text and "TS2322" in r.failure_text
    r = gate_env.gate(commands=_commands(typecheck="true"))
    assert r.passed and r.typecheck_ok is True


def test_build_failure_shows_its_output(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(commands=_commands(build="echo cannot-compile; false"))
    assert "Build output (tail):" in r.failure_text and "cannot-compile" in r.failure_text


def test_database_setup_runs_before_the_tests(gate_env):
    _add_mul(gate_env)
    r = gate_env.gate(commands=_commands(setup="echo migrated > .autominds/setup.txt"))
    assert r.passed, r.reasons
    cmds = [row["cmd"] for row in gate_env.ctx.db.query("SELECT cmd FROM tool_commands ORDER BY id")]
    assert cmds.index("echo migrated > .autominds/setup.txt") < len(cmds) - 1 - cmds[::-1].index(TEST_CMD)
    r = gate_env.gate(commands=_commands(setup="echo no-db; false"))
    assert not r.passed and "the database setup failed" in r.reasons
    assert "no-db" in r.failure_text


def test_diff_size_ignores_generated_drizzle_snapshots():
    from autominds.stations.gate import _scan_diff

    def added(path: str, n: int) -> str:
        return (f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{n} @@\n"
                + "+x\n" * n)

    diff = (added("apps/api/drizzle/meta/0001_snapshot.json", 2892)
            + added("apps/api/drizzle/meta/_journal.json", 7)
            + added("apps/api/drizzle/0001_foamy_havok.sql", 39)
            + added("apps/api/src/db/schema.ts", 43))
    assert _scan_diff(diff)[0] == 39 + 43
