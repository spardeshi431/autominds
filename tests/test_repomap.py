from pathlib import Path

from autominds.workspace.repomap import build_repo_map

PYREPO = Path(__file__).parent / "fixtures" / "pyrepo"


def test_repomap_finds_python_symbols():
    rm = build_repo_map(PYREPO)
    entry = next(f for f in rm.files if f.path == "calc/ops.py")
    assert "add" in entry.symbols
    assert entry.lang == "py"
    assert entry.lines == 2


def test_repomap_relevant_ranks_by_terms():
    rm = build_repo_map(PYREPO)
    assert rm.relevant(["add"])[0] == "calc/ops.py"
    assert rm.relevant(["zzz-nothing"]) == []


def test_repomap_multi_language_and_skips(tmp_path):
    (tmp_path / "a.js").write_text("export const foo = 1\nfunction bar() {}\nclass Baz {}\n")
    (tmp_path / "m.go").write_text("func Run() {}\nfunc (s *S) Do() {}\ntype Thing struct{}\n")
    (tmp_path / "J.java").write_text("public class J {\n  public static int size(int x) { return x; }\n}\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text("function skipped() {}\n")
    rm = build_repo_map(tmp_path)
    by = {f.path: f.symbols for f in rm.files}
    assert set(by) == {"a.js", "m.go", "J.java"}
    assert {"foo", "bar", "Baz"} <= set(by["a.js"])
    assert {"Run", "Do", "Thing"} <= set(by["m.go"])
    assert {"J", "size"} <= set(by["J.java"])


def test_render_respects_budget():
    out = build_repo_map(PYREPO).render(budget_chars=40)
    assert len(out) <= 40


def test_repomap_survives_big_and_broken_files(tmp_path):
    (tmp_path / "big.js").write_text("function huge() {}\n" + "// x\n" * 120_000)
    (tmp_path / "broken.py").symlink_to(tmp_path / "missing.py")
    (tmp_path / "ok.py").write_text("def fine(): pass\n")
    rm = build_repo_map(tmp_path)
    by = {f.path: f for f in rm.files}
    assert by["big.js"].symbols == [] and by["big.js"].lines == 0
    assert "broken.py" not in by
    assert by["ok.py"].symbols == ["fine"]
