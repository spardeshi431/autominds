"""Stack detection: work out install/test/lint/build/run commands for an unseen repo.

Pure module: inspects files only, never runs anything.
"""

import json
import re
from pathlib import Path

from pydantic import BaseModel

JUNIT = ".autominds/junit.xml"
VENV_PIP = ".venv/bin/pip install -q"


class Commands(BaseModel):
    stack: str
    install: str | None = None
    test: str | None = None
    lint: str | None = None
    build: str | None = None
    run: str | None = None
    port: int | None = None
    test_report: str | None = None


def _read(p: Path) -> str:
    try:
        return p.read_text(errors="replace")
    except OSError:
        return ""


def _detect_port(repo: Path, default: int) -> int:
    patterns = [
        (repo / "Dockerfile", r"^\s*EXPOSE\s+(\d+)"),
        (repo / "docker-compose.yml", r"^\s*-\s*[\"']?(?:\d+:)?(\d+)(?:/\w+)?[\"']?\s*$"),
        (repo / "docker-compose.yaml", r"^\s*-\s*[\"']?(?:\d+:)?(\d+)(?:/\w+)?[\"']?\s*$"),
        (repo / ".env.example", r"^\s*PORT\s*=\s*[\"']?(\d+)"),
    ]
    for path, pat in patterns:
        text = _read(path)
        if path.name.startswith("docker-compose"):
            m = re.search(r"^\s*ports:\s*\n((?:\s*-.*\n?)+)", text, re.M)
            text = m.group(1) if m else ""
        m = re.search(pat, text, re.M)
        if m:
            return int(m.group(1))
    return default


MAKE_VENV = "( [ -x .venv/bin/python ] || python3 -m venv .venv )"
UV_PIP = "uv pip install --python .venv/bin/python -q"
POETRY = "POETRY_VIRTUALENVS_IN_PROJECT=true poetry install"


def _python_install(repo: Path, pyproject: str, tools: list[str]) -> str:
    """The project's dependencies, best effort (`|| true`: one bad pin must not cost the test
    runner), then always the test tools into the project's own `.venv`."""
    editable = f"{VENV_PIP} -e '.[dev]' || {VENV_PIP} -e ."
    if (repo / "uv.lock").exists() or "[dependency-groups]" in pyproject:
        deps, pip = "( uv sync --all-groups || uv sync || true )", UV_PIP
        venv = "( [ -x .venv/bin/python ] || uv venv .venv )"
        return " && ".join([deps, venv, *(f"{pip} {t}" for t in tools)])
    if (repo / "poetry.lock").exists() or "[tool.poetry" in pyproject:
        deps = (f"( {POETRY} --with dev || {POETRY} || ( {MAKE_VENV} && ( {editable} ) ) "
                "|| true )")
        pip = ".venv/bin/python -m pip install -q"
        return " && ".join([deps, MAKE_VENV, *(f"{pip} {t}" for t in tools)])
    reqs = sorted(repo.glob("requirements*.txt"))
    if reqs:
        req = repo / "requirements.txt" if (repo / "requirements.txt").exists() else reqs[0]
        deps = f"( {VENV_PIP} -r {req.name} || true )"
    else:
        deps = f"( {editable} || true )"
    return " && ".join([MAKE_VENV, deps, *(f"{VENV_PIP} {t}" for t in tools)])


def _python(repo: Path) -> Commands:
    pyproject = _read(repo / "pyproject.toml")
    ruff = (
        "[tool.ruff" in pyproject
        or (repo / "ruff.toml").exists()
        or (repo / ".ruff.toml").exists()
    )
    install = _python_install(repo, pyproject, ["pytest", "ruff"] if ruff else ["pytest"])
    lint = ".venv/bin/python -m ruff check ." if ruff else None
    port = _detect_port(repo, 8000)
    run = None
    if (repo / "manage.py").exists():
        run = f".venv/bin/python manage.py runserver 127.0.0.1:{port}"
    else:
        cands = [c for c in ("main.py", "app.py", "app/main.py", "src/main.py") if (repo / c).exists()]
        for marker in ("FastAPI(", "Flask("):
            hit = next((c for c in cands if marker in _read(repo / c)), None)
            if not hit:
                continue
            if marker == "FastAPI(":
                module = hit[:-3].replace("/", ".")
                run = f".venv/bin/python -m uvicorn {module}:app --host 127.0.0.1 --port {port}"
            else:
                run = f".venv/bin/python -m flask --app {hit} run --port {port}"
            break
    return Commands(
        stack="python", install=install,
        test=f".venv/bin/python -m pytest -q --junitxml={JUNIT}",
        lint=lint, run=run, port=port, test_report=JUNIT,
    )


def _node(repo: Path) -> Commands:
    try:
        pkg = json.loads(_read(repo / "package.json"))
    except ValueError:
        pkg = {}
    if not isinstance(pkg, dict):
        pkg = {}
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    scripts = pkg.get("scripts") or {}
    install = "npm ci" if (repo / "package-lock.json").exists() else "npm install"
    report: str | None = None
    if "vitest" in deps:
        test = f"CI=1 npx vitest run --reporter=default --reporter=junit --outputFile={JUNIT}"
        report = JUNIT
    elif "jest" in deps:
        test = ("JEST_JUNIT_OUTPUT_DIR=.autominds CI=1 npx jest --ci --forceExit "
                "--reporters=default --reporters=jest-junit")
        install += " && npm install --no-save --silent jest-junit"
        report = JUNIT
    else:
        test = "CI=1 npm test --silent"
    return Commands(
        stack="node", install=install, test=test,
        lint="npm run lint" if "lint" in scripts else None,
        build="npm run build" if "build" in scripts else None,
        run="npm start" if "start" in scripts else None,
        port=_detect_port(repo, 3000), test_report=report,
    )


def _maven(repo: Path) -> Commands:
    mvn = "./mvnw" if (repo / "mvnw").exists() else "mvn"
    boot = "spring-boot" in _read(repo / "pom.xml")
    return Commands(
        stack="java-maven", test=f"{mvn} -q -B test",
        build=f"{mvn} -q -B -DskipTests package",
        run=f"{mvn} -q spring-boot:run" if boot else None,
        port=_detect_port(repo, 8080), test_report="**/target/surefire-reports/*.xml",
    )


def detect_commands(repo: Path) -> Commands:
    if any((repo / f).exists() for f in ("pyproject.toml", "setup.py")) or list(repo.glob("requirements*.txt")):
        return _python(repo)
    if (repo / "package.json").exists():
        return _node(repo)
    if (repo / "pom.xml").exists():
        return _maven(repo)
    if list(repo.glob("build.gradle*")):
        return Commands(
            stack="java-gradle", test="./gradlew test", build="./gradlew build -x test",
            port=_detect_port(repo, 8080), test_report="**/build/test-results/test/*.xml",
        )
    if (repo / "go.mod").exists():
        return Commands(
            stack="go", test="go test ./... -json", build="go build -o /dev/null ./...",
            port=_detect_port(repo, 8080),
        )
    return Commands(stack="unknown")


_IGNORED_PREFIXES = (".git", "readme", "license")
_IGNORED_NAMES = {"docs", ".autominds", ".venv"}


def is_greenfield(repo: Path) -> bool:
    return all(
        e.name.lower().startswith(_IGNORED_PREFIXES) or e.name.lower() in _IGNORED_NAMES
        for e in repo.iterdir()
    )
