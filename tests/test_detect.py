import json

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
    assert c.stack == "go" and c.test == "go test ./... -json" and c.build == "go build ./..."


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


def test_go_install_lint_and_serve_subcommand_run(tmp_path):
    (tmp_path / "go.mod").write_text("module x")
    (tmp_path / "cmd" / "tool").mkdir(parents=True)
    (tmp_path / "cmd" / "tool" / "main.go").write_text("package main\n\nfunc main() {}\n")
    c = detect_commands(tmp_path)
    assert c.install == "go mod download" and c.lint == "go vet ./..." and c.run is None
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal" / "serve.go").write_text(
        'package serve\nconst DefaultAddr = ":9091"\nfunc Command() *cli.Command {\n'
        '\treturn &cli.Command{Name: "serve"}\n}\nfunc run() { http.ListenAndServe(DefaultAddr, nil) }\n')
    c = detect_commands(tmp_path)
    assert c.run == "go run ./cmd/tool serve" and c.port == 9091


def test_go_main_that_serves_itself(tmp_path):
    (tmp_path / "go.mod").write_text("module x")
    (tmp_path / "main.go").write_text(
        'package main\nfunc main() { http.ListenAndServe(":8081", nil) }\n')
    c = detect_commands(tmp_path)
    assert c.run == "go run ." and c.port == 8081


def test_multiple_stacks_become_components(tmp_path):
    (tmp_path / "go.mod").write_text("module x")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text(
        '{"devDependencies": {"vitest": "1"}, "scripts": {"lint": "eslint ."}}')
    (tmp_path / "web" / "src").mkdir()
    (tmp_path / "web" / "src" / "package.json").write_text("{}")  # inside the component
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "package.json").write_text("{}")  # fixtures are not stacks
    c = detect_commands(tmp_path)
    assert c.stack == "go" and c.test == "go test ./... -json"
    assert [(x.stack, x.dir) for x in c.components] == [("node", "web")]
    web = c.components[0]
    assert web.install == "cd web && npm install" and web.lint == "cd web && npm run lint"
    assert web.test.startswith("cd web && CI=1 npx vitest run")
    assert web.test_report == "web/.autominds/junit.xml"
    from autominds.workspace.detect import Commands
    assert Commands.model_validate_json('{"stack": "go"}').components == []  # old files load


def test_monorepo_without_a_root_stack_takes_its_first_component(tmp_path):
    for d, f in (("backend", "pyproject.toml"), ("frontend", "package.json")):
        (tmp_path / d).mkdir()
        (tmp_path / d / f).write_text("{}" if f.endswith("json") else "[project]\n")
    c = detect_commands(tmp_path)
    assert c.stack == "python (backend)" and c.test.startswith("cd backend && ")
    assert [(x.stack, x.dir) for x in c.components] == [("node", "frontend")]
