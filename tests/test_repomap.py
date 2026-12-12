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


def test_repomap_lists_assets_entrypoints_subcommands_routes_and_embeds(tmp_path):
    (tmp_path / "cmd" / "tool").mkdir(parents=True)
    (tmp_path / "cmd" / "tool" / "main.go").write_text(
        "package main\n\nfunc main() { app.Root().Execute() }\n")
    (tmp_path / "internal" / "web" / "static").mkdir(parents=True)
    (tmp_path / "internal" / "web" / "web.go").write_text(
        'package web\n\n//go:embed static/*\nvar files embed.FS\n'
        'func Command() *cli.Command { return &cli.Command{Name: "serve"} }\n'
        'func Handler() { mux.HandleFunc("GET /api/items", h); http.ListenAndServe(":8080", mux) }\n')
    (tmp_path / "internal" / "web" / "static" / "index.html").write_text("<html></html>\n")
    (tmp_path / "internal" / "web" / "static" / "app.css").write_text("body {}\n")
    (tmp_path / "internal" / "web" / "static" / "vendor.min.css").write_text("x{}\n")
    (tmp_path / "internal" / "web" / "web_test.go").write_text(
        'package web\nfunc Command() { x := cli.Command{Name: "fake"}; mux.HandleFunc("/t", h) }\n')
    (tmp_path / "cli.py").write_text(
        "import argparse\np = argparse.ArgumentParser()\ns = p.add_subparsers()\n"
        "s.add_parser('ingest')\n\n@app.get('/health')\ndef health(): ...\n\n"
        "if __name__ == '__main__':\n    main()\n")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text('{"name": "ui", "bin": {"ui": "./bin/ui.js"}}')
    (tmp_path / "web" / "App.tsx").write_text("export function App() {}\n")
    rm = build_repo_map(tmp_path)
    assert "cmd/tool/main.go (go main)" in rm.entrypoints
    assert "cli.py (__main__)" in rm.entrypoints and "web/bin/ui.js (npm bin ui)" in rm.entrypoints
    assert rm.servers == ["internal/web/web.go"]
    assert set(rm.subcommands) == {"serve", "ingest"}  # test files declare nothing
    assert set(rm.routes) == {"GET /api/items", "/health"}
    assert rm.embeds == ["internal/web: static/*"]
    assert set(rm.assets()) == {"internal/web/static/index.html", "internal/web/static/app.css",
                                "web/App.tsx"}
    by = {f.path: f for f in rm.files}
    assert by["internal/web/static/index.html"].lang == "html" and "App" in by["web/App.tsx"].symbols


def test_old_repo_map_json_still_loads():
    from autominds.workspace.repomap import RepoMap
    rm = RepoMap.model_validate_json('{"files": [{"path": "a.py", "lang": "py", "lines": 1, '
                                     '"symbols": []}]}')
    assert rm.entrypoints == [] and rm.routes == {} and rm.assets() == []
