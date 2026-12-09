import pytest

from autominds.artifacts import ContractItem
from autominds.workspace.git import Git
from autominds.workspace.testdiff import (
    analyze_test_changes,
    check_contract,
    count_test_defs,
    find_skip_markers,
    is_test_file,
)


@pytest.mark.parametrize("path", [
    "test_a.py", "pkg/a_test.py", "web/a.test.ts", "web/a.spec.jsx", "src/test/java/A.java",
    "x/a_test.go", "tests/helper.py", "test/x.txt", "web/__tests__/a.js"])
def test_is_test_file_true(path):
    assert is_test_file(path)


@pytest.mark.parametrize("path", ["calc/ops.py", "src/main.ts", "latest.py", "contest/a.py"])
def test_is_test_file_false(path):
    assert not is_test_file(path)


def test_count_test_defs():
    text = "def test_a(): pass\ndef test_b(): pass\nit('x', () => 1)\ntest('y', f)\n@Test\nfunc TestZ(t *T) {}\nlatest(1)"
    assert count_test_defs(text, "x") == 6


def test_find_skip_markers():
    text = "@pytest.mark.skip\npytest.skip('x')\nxit('a')\n@Disabled\nt.Skip('z')\nclean"
    found = find_skip_markers(text)
    assert {"@pytest.mark.skip", "pytest.skip(", "xit(", "@Disabled", "t.Skip("} <= set(found)
    assert find_skip_markers("def test_a(): pass") == []


def _git(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    return Git(ctx.shell, ctx.run_id, ctx.workdir, agent="gate"), ctx.workdir


def test_analyze_test_changes(ctx_factory):
    git, repo = _git(ctx_factory)
    base = git.head_sha()
    t = repo / "tests" / "test_calc.py"
    t.write_text(t.read_text().replace("def test_add_negative", "@pytest.mark.skip\ndef test_add_negative"))
    (repo / "tests" / "test_new.py").write_text("def test_n(): pass\n")
    git.stage_all()
    ch = analyze_test_changes(git, base)
    assert ch.modified_existing == ["tests/test_calc.py"]
    assert ch.skipped_added == ["tests/test_calc.py: @pytest.mark.skip"]
    assert ch.deleted == [] and ch.removed_defs == {}


def test_analyze_detects_deletion_and_removed_defs(ctx_factory):
    git, repo = _git(ctx_factory)
    base = git.head_sha()
    t = repo / "tests" / "test_calc.py"
    t.write_text("from calc import add\n\n\ndef test_add_ints():\n    assert add(1, 2) == 3\n")
    git.stage_all()
    assert analyze_test_changes(git, base).removed_defs == {"tests/test_calc.py": 1}
    t.unlink()
    git.stage_all()
    assert analyze_test_changes(git, base).deleted == ["tests/test_calc.py"]


def test_check_contract(ctx_factory):
    _, repo = _git(ctx_factory)
    items = [ContractItem(id="C-1", kind="symbol", value="add"),
             ContractItem(id="C-2", kind="symbol", value="divide"),
             ContractItem(id="C-3", kind="file", value="calc/ops.py"),
             ContractItem(id="C-4", kind="file", value="calc/nope.py"),
             ContractItem(id="C-5", kind="symbol", value="test_add_ints")]  # only in a test file
    assert check_contract(repo, items) == ["C-2", "C-4", "C-5"]


def test_check_contract_grep_error_is_reported(ctx_factory, tmp_path):
    ctx = ctx_factory(repo="pyrepo")
    errs: list[str] = []
    items = [ContractItem(id="C-1", kind="symbol", value="add")]
    # not a git repo: git grep exits 128
    assert check_contract(tmp_path, items, shell=ctx.shell, run_id=ctx.run_id, errors=errs) == ["C-1"]
    assert errs == ["C-1"]
