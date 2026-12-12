"""Stack detection: work out install/test/lint/build/run commands for an unseen repo.

Pure module: inspects files only, never runs anything.
"""

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from autominds.workspace.repomap import SKIP_DIRS, go_cli_facts

JUNIT = ".autominds/junit.xml"
VENV_PIP = ".venv/bin/pip install -q"


class Component(BaseModel):
    """Another stack of the same repo (a frontend next to a Go backend, a service of a
    monorepo). Its commands already `cd` into `dir` and run from the repo root."""
    stack: str
    dir: str = "."
    install: str | None = None
    test: str | None = None
    lint: str | None = None
    build: str | None = None
    run: str | None = None
    port: int | None = None
    test_report: str | None = None


class Commands(BaseModel):
    stack: str
    install: str | None = None
    test: str | None = None
    lint: str | None = None
    build: str | None = None
    run: str | None = None
    port: int | None = None
    test_report: str | None = None
    # optional: the repo's other stacks; old commands.json files load without it
    components: list[Component] = Field(default_factory=list)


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


def _gradle(repo: Path) -> Commands:
    return Commands(
        stack="java-gradle", test="./gradlew test", build="./gradlew build -x test",
        port=_detect_port(repo, 8080), test_report="**/build/test-results/test/*.xml",
    )


SERVE_WORDS = ("serve", "server", "web", "http", "start", "run", "dashboard", "ui")


def _go(repo: Path) -> Commands:
    """A main package under cmd/ (or the root) that serves: `go run <pkg> <serve-subcommand>`;
    a main package that starts a server itself: `go run <pkg>`; otherwise no run command."""
    subcommands, mains, serving_mains, port = go_cli_facts(repo)
    pkg = next((m for m in mains if m.startswith("./cmd/")), mains[0] if mains else None)
    run = None
    if pkg:
        sub = next((w for w in SERVE_WORDS if w in subcommands), None)
        if sub:
            run = f"go run {pkg} {sub}"
        elif pkg in serving_mains:
            run = f"go run {pkg}"
    return Commands(
        stack="go", install="go mod download", test="go test ./... -json",
        lint="go vet ./...", build="go build ./...", run=run,
        port=_detect_port(repo, port or 8080),
    )


# a stack, by its marker file(s), in priority order: the first one found at the root is primary
_STACKS = (
    ("python", lambda d: any((d / f).exists() for f in ("pyproject.toml", "setup.py"))
     or bool(list(d.glob("requirements*.txt"))), _python),
    ("node", lambda d: (d / "package.json").exists(), _node),
    ("java-maven", lambda d: (d / "pom.xml").exists(), _maven),
    ("java-gradle", lambda d: bool(list(d.glob("build.gradle*"))), _gradle),
    ("go", lambda d: (d / "go.mod").exists(), _go),
)
COMPONENT_DIRS = 2  # how deep below the root other stacks are looked for (web/, apps/web/)


def _found(d: Path) -> list[Commands]:
    return [detect(d) for _, marker, detect in _STACKS if marker(d)]


def _in_dir(c: Commands, rel: str) -> Component:
    def cd(cmd: str | None) -> str | None:
        return f"cd {rel} && {cmd}" if cmd and rel != "." else cmd

    report = c.test_report
    if report and rel != "." and not report.startswith("**/"):
        report = f"{rel}/{report}"
    return Component(stack=c.stack, dir=rel, install=cd(c.install), test=cd(c.test),
                     lint=cd(c.lint), build=cd(c.build), run=cd(c.run), port=c.port,
                     test_report=report)


def _sub_dirs(repo: Path) -> list[Path]:
    out: list[Path] = []
    level = [repo]
    for _ in range(COMPONENT_DIRS):
        level = [d for p in level for d in sorted(p.iterdir())
                 if d.is_dir() and d.name not in SKIP_DIRS and not d.name.startswith(".")
                 and d.name not in {"test", "tests", "testdata", "fixtures", "examples", "docs"}]
        out += level
    return out


def detect_commands(repo: Path) -> Commands:
    """The root's stack is primary (python, node, maven, gradle, go in that order); every other
    stack, at the root or in a folder up to COMPONENT_DIRS deep, is a component. A repo with no
    stack at its root takes its first component as primary."""
    repo = Path(repo)
    root = _found(repo)
    components = [_in_dir(c, ".") for c in root[1:]]
    for d in _sub_dirs(repo):
        rel = d.relative_to(repo).as_posix()
        if any(rel.startswith(f"{c.dir}/") for c in components if c.dir != "."):
            continue  # a stack inside another component belongs to it
        components += [_in_dir(c, rel) for c in _found(d)]
    if root:
        primary = root[0]
    elif components:
        first = components.pop(0)
        primary = Commands(**first.model_dump(exclude={"dir"}))
        if first.dir != ".":
            primary.stack = f"{first.stack} ({first.dir})"
    else:
        return Commands(stack="unknown")
    primary.components = components
    return primary


_IGNORED_PREFIXES = (".git", "readme", "license")
_IGNORED_NAMES = {"docs", ".autominds", ".venv"}


def is_greenfield(repo: Path) -> bool:
    return all(
        e.name.lower().startswith(_IGNORED_PREFIXES) or e.name.lower() in _IGNORED_NAMES
        for e in repo.iterdir()
    )
