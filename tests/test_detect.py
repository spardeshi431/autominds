import json
import os
import shutil
import subprocess

import pytest

from autominds.workspace.detect import detect_commands, is_greenfield


def test_detect_python_pytest(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask\n")
    (tmp_path / "tests").mkdir()
    c = detect_commands(tmp_path)
    assert c.stack == "python"
    assert "pytest" in c.test and c.port == 8000
    assert c.test_report == ".autominds/junit.xml"
    assert "-r requirements.txt" in c.install
    assert c.install.endswith("&& .venv/bin/pip install -q pytest")
    assert c.lint is None and c.run is None


def test_python_pyproject_ruff_and_fastapi(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length=100\n")
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    c = detect_commands(tmp_path)
    assert "-e '.[dev]' || .venv/bin/pip install -q -e ." in c.install
    assert c.install.endswith("pytest && .venv/bin/pip install -q ruff")
    assert c.lint == ".venv/bin/python -m ruff check ."
    assert c.run == ".venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port {port}".replace("{port}", "8000")


def test_python_flask_and_django(tmp_path):
    (tmp_path / "requirements.txt").write_text("")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("app = Flask(__name__)")
    assert detect_commands(tmp_path).run == ".venv/bin/python -m flask --app app/main.py run --port 8000"
    (tmp_path / "manage.py").write_text("")
    assert detect_commands(tmp_path).run == ".venv/bin/python manage.py runserver 127.0.0.1:8000"


def test_python_requirements_prefers_plain(tmp_path):
    (tmp_path / "requirements-dev.txt").write_text("")
    (tmp_path / "requirements.txt").write_text("")
    assert "-r requirements.txt" in detect_commands(tmp_path).install


def test_detect_node_vitest(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({
        "devDependencies": {"vitest": "1"},
        "scripts": {"lint": "x", "build": "y", "start": "z"}}))
    (tmp_path / "package-lock.json").write_text("{}")
    c = detect_commands(tmp_path)
    assert c.install == "npm ci" and "junit" in c.test
    assert c.test.startswith("CI=1 npx vitest run")
    assert c.lint == "npm run lint" and c.build == "npm run build" and c.run == "npm start"
    assert c.port == 3000 and c.test_report == ".autominds/junit.xml"


def test_detect_node_jest_and_plain(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"jest": "1"}}))
    c = detect_commands(tmp_path)
    assert c.install == "npm install && npm install --no-save --silent jest-junit"
    assert "JEST_JUNIT_OUTPUT_DIR=.autominds" in c.test and c.lint is None
    (tmp_path / "package.json").write_text("{}")
    c = detect_commands(tmp_path)
    assert c.test == "CI=1 npm test --silent" and c.test_report is None


def test_detect_maven(tmp_path):
    (tmp_path / "pom.xml").write_text("<project>spring-boot</project>")
    c = detect_commands(tmp_path)
    assert c.stack == "java-maven" and c.test == "mvn -q -B test" and c.port == 8080
    assert c.run == "mvn -q spring-boot:run"
    assert c.build == "mvn -q -B -DskipTests package"
    assert c.test_report == "**/target/surefire-reports/*.xml"  # A1-M7: every module
    (tmp_path / "mvnw").write_text("")
    assert detect_commands(tmp_path).test == "./mvnw -q -B test"


def test_detect_gradle_and_go(tmp_path):
    (tmp_path / "build.gradle.kts").write_text("")
    c = detect_commands(tmp_path)
    assert c.stack == "java-gradle" and c.build == "./gradlew build -x test"
    assert c.test_report == "**/build/test-results/test/*.xml"  # A1-M7: every module
    g = tmp_path / "g"
    g.mkdir()
    (g / "go.mod").write_text("module x")
    c = detect_commands(g)
    assert c.stack == "go" and c.test == "go test ./... -json" and c.build == "go build -o /dev/null ./..."


@pytest.mark.skipif(shutil.which("go") is None, reason="needs the go toolchain")
def test_go_build_check_leaves_no_binary_in_the_repo(tmp_path):
    """The gate's build check must not drop the compiled program where the merge step commits it."""
    (tmp_path / "go.mod").write_text("module example.com/hc\n\ngo 1.21\n")
    (tmp_path / "main.go").write_text("package main\n\nfunc main() {}\n")
    build = detect_commands(tmp_path).build
    r = subprocess.run(build, shell=True, cwd=tmp_path, capture_output=True, text=True,
                       env={**os.environ, "GOFLAGS": "-mod=mod", "GOTOOLCHAIN": "local"})
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == ["go.mod", "main.go"]


def test_port_detection(tmp_path):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "Dockerfile").write_text("FROM x\nEXPOSE 5000/tcp\n")
    assert detect_commands(tmp_path).port == 5000
    (tmp_path / "Dockerfile").unlink()
    (tmp_path / ".env.example").write_text("PORT=4321\n")
    assert detect_commands(tmp_path).port == 4321


def test_detect_unknown_has_no_test(tmp_path):
    c = detect_commands(tmp_path)
    assert c.stack == "unknown" and c.test is None and c.install is None and c.port is None


def test_is_greenfield(tmp_path):
    (tmp_path / "README.md").write_text("x")
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / ".autominds").mkdir()
    (tmp_path / "LICENSE").write_text("x")
    assert is_greenfield(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x")
    assert not is_greenfield(tmp_path)


def test_ruff_subtable_detected(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.ruff.lint]\nselect=['E']\n")
    assert detect_commands(tmp_path).lint == ".venv/bin/python -m ruff check ."


# ---------------------------------------------------------------- python install robustness (A1-I4)

import os  # noqa: E402
import subprocess  # noqa: E402

SHIM = """#!/bin/bash
echo "$(basename "$0") $*" >> "$SHIM_LOG"
case "$(basename "$0") $*" in
  "python3 -m venv .venv") mkdir -p .venv/bin
     for t in pip python; do cp "$0" .venv/bin/$t; done; exit 0 ;;
  "uv venv .venv") mkdir -p .venv/bin; cp "$0" .venv/bin/python; exit 0 ;;
esac
for bad in $SHIM_FAIL; do [[ "$(basename "$0") $*" == *"$bad"* ]] && exit 1; done
exit 0
"""


def _run_install(tmp_path, cmd, fail=""):
    shims = tmp_path / "shims"
    shims.mkdir(exist_ok=True)
    for name in ("python3", "uv", "poetry"):
        (shims / name).write_text(SHIM)
        (shims / name).chmod(0o755)
    log = tmp_path / "log.txt"
    env = {"PATH": f"{shims}:/usr/bin:/bin", "SHIM_LOG": str(log), "SHIM_FAIL": fail,
           "HOME": str(tmp_path)}
    code = subprocess.run(["bash", "-c", cmd], cwd=tmp_path, env=env, check=False).returncode
    return code, log.read_text().splitlines() if log.exists() else []


def test_python_install_always_installs_pytest_when_requirements_fail(tmp_path):
    (tmp_path / "requirements.txt").write_text("broken==0\n")
    cmd = detect_commands(tmp_path).install
    code, calls = _run_install(tmp_path, cmd, fail="requirements.txt")
    assert code == 0 and "pip install -q pytest" in calls, calls


def test_python_install_editable_fallbacks_then_pytest(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    cmd = detect_commands(tmp_path).install
    code, calls = _run_install(tmp_path, cmd, fail="-e")
    assert code == 0 and calls[-1] == "pip install -q pytest", calls


def test_python_uv_lock_uses_uv_sync(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    (tmp_path / "uv.lock").write_text("")
    cmd = detect_commands(tmp_path).install
    assert "uv sync --all-groups" in cmd
    code, calls = _run_install(tmp_path, cmd, fail="sync")
    assert code == 0 and calls[-1] == "uv pip install --python .venv/bin/python -q pytest", calls


def test_python_dependency_groups_use_uv(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n[dependency-groups]\ndev=['pytest']\n")
    assert "uv sync --all-groups" in detect_commands(tmp_path).install


def test_python_poetry_lock_uses_poetry_in_project_venv(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.poetry]\nname='x'\n")
    (tmp_path / "poetry.lock").write_text("")
    cmd = detect_commands(tmp_path).install
    assert "POETRY_VIRTUALENVS_IN_PROJECT=true poetry install --with dev" in cmd
    code, calls = _run_install(tmp_path, cmd, fail="poetry")  # poetry missing or failing
    assert code == 0 and calls[-1] == "python -m pip install -q pytest", calls
    assert os.path.isdir(tmp_path / ".venv")


def test_jest_force_exits(tmp_path):
    """A1-M6: an open handle must not hang the gate until the command timeout."""
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {"jest": "29"}}))
    assert "--forceExit" in detect_commands(tmp_path).test


def test_jvm_reports_found_in_every_module(tmp_path):
    """A1-M7: multi-module builds write reports under each module."""
    (tmp_path / "pom.xml").write_text("<project/>")
    assert detect_commands(tmp_path).test_report == "**/target/surefire-reports/*.xml"
    (tmp_path / "pom.xml").unlink()
    (tmp_path / "build.gradle").write_text("")
    assert detect_commands(tmp_path).test_report == "**/build/test-results/test/*.xml"


def _pkg(path, **pkg):
    path.mkdir(parents=True, exist_ok=True)
    (path / "package.json").write_text(json.dumps(pkg))


def test_pnpm_lockfile_uses_pnpm_for_everything(tmp_path):
    _pkg(tmp_path, devDependencies={"vitest": "1"},
         scripts={"lint": "x", "build": "y", "start": "z"})
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    c = detect_commands(tmp_path)
    assert "npm ci" not in c.install and "corepack enable pnpm" in c.install
    assert "pnpm install --frozen-lockfile" in c.install and "CI=1" in c.install
    assert "pnpm exec vitest run" in c.test and c.test_report == ".autominds/junit.xml"
    assert c.lint.endswith("pnpm run lint") and c.build.endswith("pnpm run build")
    assert c.run.endswith("pnpm start")


@pytest.mark.parametrize("marker", ["workspace", "packageManager"])
def test_pnpm_found_without_a_lockfile(tmp_path, marker):
    if marker == "workspace":
        _pkg(tmp_path)
        (tmp_path / "pnpm-workspace.yaml").write_text("packages: ['apps/*']\n")
    else:
        _pkg(tmp_path, packageManager="pnpm@9.12.0")
    c = detect_commands(tmp_path)
    assert c.test.endswith("pnpm test") and "--no-frozen-lockfile" in c.install


def test_pnpm_jest_keeps_jest_junit_out_of_the_pnpm_store(tmp_path):
    _pkg(tmp_path, devDependencies={"jest": "29"})
    (tmp_path / "pnpm-lock.yaml").write_text("")
    c = detect_commands(tmp_path)
    assert "npm install --silent --no-save --prefix .autominds/tools jest-junit" in c.install
    assert '--reporters="$PWD/.autominds/tools/node_modules/jest-junit"' in c.test
    assert "pnpm exec jest" in c.test


def test_typecheck_prefers_the_repo_script_then_tsc(tmp_path):
    _pkg(tmp_path, devDependencies={"typescript": "5"}, scripts={"typecheck": "tsc -b"})
    (tmp_path / "tsconfig.json").write_text("{}")
    assert detect_commands(tmp_path).typecheck == "npm run typecheck"
    _pkg(tmp_path, devDependencies={"typescript": "5"})
    assert detect_commands(tmp_path).typecheck == "npx tsc --noEmit -p tsconfig.json"
    _pkg(tmp_path, devDependencies={"typescript": "5"}, scripts={"build": "tsc -p ."})
    assert detect_commands(tmp_path).typecheck is None  # the build already type checks
    (tmp_path / "tsconfig.json").unlink()
    _pkg(tmp_path, devDependencies={"typescript": "5"})
    assert detect_commands(tmp_path).typecheck is None


def test_postgres_found_in_a_workspace_package(tmp_path):
    _pkg(tmp_path)
    (tmp_path / "pnpm-workspace.yaml").write_text("packages: ['apps/*']\n")
    _pkg(tmp_path / "apps" / "api", dependencies={"pg": "8"}, scripts={"db:migrate": "x"})
    c = detect_commands(tmp_path)
    assert c.services == ["postgres"]
    _pkg(tmp_path, scripts={"db:migrate": "node migrate.js"})
    assert detect_commands(tmp_path).setup.endswith("pnpm run db:migrate")


def test_prisma_on_postgres_gets_its_migrations(tmp_path):
    _pkg(tmp_path, dependencies={"@prisma/client": "5"}, devDependencies={"prisma": "5"})
    (tmp_path / "prisma").mkdir()
    (tmp_path / "prisma" / "schema.prisma").write_text(
        'datasource db {\n  provider = "postgresql"\n  url = env("DATABASE_URL")\n}\n')
    c = detect_commands(tmp_path)
    assert c.services == ["postgres"]
    assert c.setup == ("npx prisma generate && npx prisma db push --skip-generate "
                       "--accept-data-loss")
    (tmp_path / "prisma" / "migrations").mkdir()
    assert detect_commands(tmp_path).setup == "npx prisma generate && npx prisma migrate deploy"


def test_prisma_on_sqlite_needs_no_database(tmp_path):
    _pkg(tmp_path, dependencies={"@prisma/client": "5"})
    (tmp_path / "prisma").mkdir()
    (tmp_path / "prisma" / "schema.prisma").write_text('datasource db {\n  provider = "sqlite"\n}\n')
    c = detect_commands(tmp_path)
    assert c.services == [] and c.setup is None


def test_python_postgres_and_alembic(tmp_path):
    (tmp_path / "requirements.txt").write_text("fastapi\npsycopg2-binary==2.9\n")
    c = detect_commands(tmp_path)
    assert c.services == ["postgres"] and c.setup is None
    (tmp_path / "alembic.ini").write_text("[alembic]\n")
    assert detect_commands(tmp_path).setup == ".venv/bin/python -m alembic upgrade head"


@pytest.mark.parametrize("name,text", [
    (".env.example", "DATABASE_URL=postgresql://u:p@localhost:5432/db\n"),
    ("docker-compose.yml", "services:\n  db:\n    image: postgres:16-alpine\n"),
])
def test_postgres_found_in_env_examples_and_compose(tmp_path, name, text):
    _pkg(tmp_path)
    (tmp_path / name).write_text(text)
    assert detect_commands(tmp_path).services == ["postgres"]


def test_sqlite_repo_needs_no_database(tmp_path):
    (tmp_path / "requirements.txt").write_text("sqlalchemy\n")
    (tmp_path / ".env.example").write_text("DATABASE_URL=sqlite:///./app.db\n")
    assert detect_commands(tmp_path).services == []


def test_npm_repo_without_typescript_is_unchanged(tmp_path):
    _pkg(tmp_path, dependencies={"express": "4"}, scripts={"test": "node --test"})
    (tmp_path / "package-lock.json").write_text("{}")
    c = detect_commands(tmp_path)
    assert c.install == "npm ci" and c.test == "CI=1 npm test --silent"
    assert c.typecheck is None and c.setup is None and c.services == []
