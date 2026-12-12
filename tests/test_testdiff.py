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


# ---------------------------------------------------------------- contract normalisation (A1-C1)

FASTAPI = '''from fastapi import FastAPI
app = FastAPI()

@app.post("/shorten", status_code=201)
def shorten(req: dict) -> dict:
    return {"code": "abc"}

@app.get("/stats/{short_code}")
def stats(short_code: str):
    return {"hits": 0}

@app.get("/{code}")
def follow(code: str): ...

@app.get("/todos")
def list_todos(tag: str | None = None): ...

@app.get("/tags")
def tags(): ...

class TodoStore:
    def add_todo(self, title, tags=None): ...
'''
FLASK = '''from flask import Blueprint
bp = Blueprint("links", __name__, url_prefix="/links")

@bp.route("/visits/<string:slug>")
def visits(slug): ...
'''
EXPRESS = '''import express from "express";
const statsRouter = express.Router();
statsRouter.get('/:code', (req, res) => res.json({ hits: 0 }));
export function createApp() {
  const app = express();
  app.use('/metrics', statsRouter);
  app.get('/notes', (req, res) => res.json({ items: [], total: 0 }));
  return app;
}
'''
SPRING = '''@RestController
@RequestMapping("/items")
public class ItemController {
    @GetMapping("/low-stock")
    public List<Item> findLowStock(@RequestParam(defaultValue = "5") int threshold) { return null; }
}
'''
CLI = 'parser.add_argument("--port", type=int)\n'
GO = 'package main\n\nfunc main() { addr := ":" + os.Getenv("PORT"); _ = addr }\n'


@pytest.fixture
def contract_repo(tmp_path):
    repo = tmp_path / "contract-repo"
    files = {"app/main.py": FASTAPI, "web/links.py": FLASK, "src/app.js": EXPRESS,
             "src/main/java/ItemController.java": SPRING, "cli.py": CLI, "cmd/server/main.go": GO,
             "README.md": "curl -X DELETE localhost:8000/archive/{id}\nuse `purge_all()`\n"
                          "    uvicorn app.main:app --reload-delay 1\n",
             "tests/test_routes.py": '@app.get("/only-in-tests")\ndef helper_only_in_tests(): ...\n'}
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    import subprocess
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    return repo


@pytest.mark.parametrize("kind,value", [
    # routes as the bench problems phrase them: method prefixes, path params, query strings
    ("route", "POST /shorten"),
    ("route", "`POST /shorten`"),
    ("route", "GET /stats/{code}"),          # FastAPI param named differently in code
    ("route", "GET /{code}"),                # only a parameter: cannot be checked statically
    ("route", "GET /items/low-stock?threshold=<int>"),  # Spring class + method mappings
    ("route", "/items/low-stock"),
    ("route", "GET /notes?page=<int>&size=<int>"),
    ("route", "GET /todos?tag=x"),
    ("route", "GET /tags"),
    ("route", "GET /metrics/:code"),         # Express router mounted under a prefix
    ("route", "GET /links/visits/<slug>"),   # Flask blueprint url_prefix
    ("route", "http://localhost:8000/shorten"),
    ("route", "GET, POST /shorten"),
    # response shapes are left to the reviewer and final QA
    ("response_shape", '{"code": "<code>"}'),
    ("response_shape", '{"items": [...], "total": <int>, "page": <int>, "size": <int>}'),
    # signatures and qualified names reduce to the symbol name
    ("symbol", "def shorten(url: str) -> str"),
    ("symbol", "createApp()"),
    ("symbol", "app.main:app"),
    ("symbol", "TodoStore.add_todo"),
    ("symbol", "class TodoStore"),
    ("symbol", "List<Item> findLowStock(int threshold)"),
    ("symbol", "`createApp` exported from `src/app.js`"),
    ("field", "tags"),
    ("field", '"tags": ["<str>"]'),
    ("field", "hits: int"),
    ("cli_flag", "--port <n>"),
    # an environment variable is read by name, never as `$PORT`, outside shell scripts
    ("cli_flag", "$PORT"),
    ("other", "`$PORT`"),
    ("symbol", "${PORT}"),
    ("other", "${PORT:-8080}"),
    # a flag of the run command lives in the README or a run config, not in the code
    ("cli_flag", "--reload-delay"),
    ("other", "The service listens on the port given by the PORT environment variable"),
    ("file", "./app/main.py"),
    ("file", "src/main/java/*.java"),
])
def test_check_contract_found_with_bench_phrasing(contract_repo, kind, value):
    assert check_contract(contract_repo, [ContractItem(id="C-1", kind=kind, value=value)]) == []


@pytest.mark.parametrize("kind,value", [
    ("route", "GET /nope"),
    ("route", "DELETE /archive/{id}"),        # only in README.md
    ("route", "GET /only-in-tests"),          # only in a test file
    ("route", "POST /shortener"),             # a longer name than the real route
    ("symbol", "def purge_all()"),            # only in README.md
    ("symbol", "helper_only_in_tests()"),
    ("symbol", "def missing_fn(x: int) -> int"),
    ("field", "nonexistent_field"),
    ("cli_flag", "--verbose"),
    ("cli_flag", "$DATABASE_URL"),
    ("file", "app/nope.py"),
])
def test_check_contract_missing_with_bench_phrasing(contract_repo, kind, value):
    assert check_contract(contract_repo, [ContractItem(id="C-1", kind=kind, value=value)]) == ["C-1"]


@pytest.mark.parametrize("value, present", [
    ("README", "README.md"), ("readme", "README.md"), ("LICENSE", "LICENSE.txt"),
    ("docs/README", "docs/README.rst"),
])
def test_file_contract_without_extension_accepts_a_doc_variant(tmp_path, value, present):
    (tmp_path / present).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / present).write_text("x")
    assert check_contract(tmp_path, [ContractItem(id="C-1", kind="file", value=value)]) == []


@pytest.mark.parametrize("value, present", [
    ("Dockerfile", "Dockerfile.dev"), ("README", "README.py"), ("go.mod", "go.mod.md"),
    ("Makefile", "makefile.txt.bak"),
])
def test_file_contract_does_not_stretch_beyond_doc_suffixes(tmp_path, value, present):
    (tmp_path / present).write_text("x")
    assert check_contract(tmp_path, [ContractItem(id="C-1", kind="file", value=value)]) == ["C-1"]


@pytest.fixture
def go_repo(tmp_path):
    """A scaffolded Go app whose README names itself, as a developer writes it to satisfy C-8."""
    import subprocess
    files = {"README.md": "# App\n\n### C-8 [other] README.md\n", "main.go": GO,
             "Dockerfile": "FROM golang:1.21\nCOPY . .\nRUN go build -o app\nCMD [\"./app\"]\n"}
    for rel, text in files.items():
        (tmp_path / rel).write_text(text)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


@pytest.mark.parametrize("value", ["README.md", "Dockerfile", "`Dockerfile`", "./README.md", "readme"])
def test_other_contract_naming_a_file_is_found_by_the_file(go_repo, value):
    # the analyst may file a path under `other`: grepping the code for its name can never pass,
    # since a README's own mention of itself is a doc file and a Dockerfile does not name itself
    assert check_contract(go_repo, [ContractItem(id="C-1", kind="other", value=value)]) == []


@pytest.mark.parametrize("value", ["Makefile", "docker-compose.yml", "**kwargs"])
def test_other_contract_naming_an_absent_file_is_missing(go_repo, value):
    assert check_contract(go_repo, [ContractItem(id="C-1", kind="other", value=value)]) == ["C-1"]


def test_test_only_items_are_names_that_live_only_in_test_files(contract_repo):
    from autominds.workspace.testdiff import items_only_in_tests
    items = [ContractItem(id="C-1", kind="symbol", value="helper_only_in_tests()"),
             ContractItem(id="C-2", kind="symbol", value="createApp()"),
             ContractItem(id="C-3", kind="symbol", value="brand_new_fn"),
             ContractItem(id="C-4", kind="route", value="/only-in-tests"),
             ContractItem(id="C-5", kind="field", value="helper_only_in_tests")]
    assert items_only_in_tests(contract_repo, items) == ["C-1", "C-5"]
