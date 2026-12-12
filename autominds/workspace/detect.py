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
    # type check (`tsc --noEmit` or the repo's own script): the gate fails a task that breaks it
    typecheck: str | None = None
    # brings the database schema up to date (migrations); runs after install and before the tests
    setup: str | None = None
    # services the tests need, which the factory starts for the run: "postgres"
    services: list[str] = []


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
    postgres = needs_postgres(repo)
    setup = None
    if postgres and (repo / "alembic.ini").exists():
        setup = ".venv/bin/python -m alembic upgrade head"
    return Commands(
        stack="python", install=install,
        test=f".venv/bin/python -m pytest -q --junitxml={JUNIT}",
        lint=lint, run=run, port=port, test_report=JUNIT,
        setup=setup, services=["postgres"] if postgres else [],
    )


PG_DEPS = {"pg", "postgres", "pg-promise", "slonik", "@vercel/postgres"}
PG_PY = re.compile(r"psycopg|asyncpg|pg8000", re.IGNORECASE)
PG_URL = re.compile(r"postgres(?:ql)?(?:\+\w+)?://", re.IGNORECASE)
PRISMA_PG = re.compile(r'provider\s*=\s*"postgres(?:ql)?"')
COMPOSE_PG = re.compile(r"^\s*image:\s*[\"']?(?:[\w./-]*/)?postgres\b", re.MULTILINE)
ENV_EXAMPLES = (".env.example", ".env.sample", ".env.template", ".env.test", ".env.dist")
# package.json files of a monorepo's workspaces, besides the root one
WORKSPACE_GLOBS = ("*/package.json", "*/*/package.json")


def _package_jsons(repo: Path) -> list[dict]:
    out = []
    for path in [repo / "package.json", *(p for g in WORKSPACE_GLOBS for p in sorted(repo.glob(g)))]:
        if "node_modules" in path.parts or not path.is_file():
            continue
        try:
            pkg = json.loads(_read(path))
        except ValueError:
            continue
        if isinstance(pkg, dict):
            out.append(pkg)
    return out


def _deps(pkg: dict) -> dict:
    deps = {}
    for key in ("dependencies", "devDependencies"):
        if isinstance(pkg.get(key), dict):
            deps.update(pkg[key])
    return deps


def _prisma_schemas(repo: Path) -> list[Path]:
    globs = ("prisma/schema.prisma", "*/prisma/schema.prisma", "*/*/prisma/schema.prisma",
             "prisma/schema/*.prisma")
    return [p for g in globs for p in sorted(repo.glob(g)) if "node_modules" not in p.parts]


def needs_postgres(repo: Path) -> bool:
    """The repo talks to Postgres: a Postgres driver, a Prisma schema on postgresql, a Postgres
    URL in an example env file, or a postgres service in a compose file."""
    if any(PG_DEPS & set(_deps(pkg)) for pkg in _package_jsons(repo)):
        return True
    if any(PRISMA_PG.search(_read(p)) for p in _prisma_schemas(repo)):
        return True
    py = [repo / "pyproject.toml", repo / "setup.py", *sorted(repo.glob("requirements*.txt"))]
    if any(PG_PY.search(_read(p)) for p in py):
        return True
    if any(PG_URL.search(_read(repo / n)) for n in ENV_EXAMPLES):
        return True
    compose = ("docker-compose.yml", "docker-compose.yaml", "compose.yaml", "compose.yml")
    return any(COMPOSE_PG.search(_read(repo / n)) for n in compose)


# pnpm through corepack when it is not installed; the version a repo pins is fetched without a prompt
COREPACK = "COREPACK_ENABLE_DOWNLOAD_PROMPT=0"
PNPM_READY = (f"( command -v pnpm >/dev/null || {COREPACK} corepack enable pnpm "
              "|| npm install -g --silent pnpm ) && " + f"{COREPACK} pnpm --version >/dev/null")
TYPECHECK_SCRIPTS = ("typecheck", "type-check", "check-types", "types:check", "tsc")
MIGRATE_SCRIPTS = ("db:migrate", "migrate", "migration:run", "migrate:deploy", "prisma:migrate",
                   "db:push")
# jest-junit kept out of the repo's own node_modules (a pnpm store must not be touched by npm)
JEST_TOOLS = ".autominds/tools"


def _is_pnpm(repo: Path, pkg: dict) -> bool:
    return ((repo / "pnpm-lock.yaml").exists() or (repo / "pnpm-workspace.yaml").exists()
            or str(pkg.get("packageManager") or "").startswith("pnpm@"))


def _node_typecheck(repo: Path, deps: dict, scripts: dict, pm: str, x: str) -> str | None:
    name = next((n for n in TYPECHECK_SCRIPTS if n in scripts), None)
    if name:
        return f"{pm} run {name}"
    if not (repo / "tsconfig.json").exists() or "typescript" not in deps:
        return None
    if re.search(r"\btsc\b|\bnest build\b", str(scripts.get("build") or "")):
        return None  # the build already type checks
    return f"{x} tsc --noEmit -p tsconfig.json"


def _node_setup(repo: Path, deps: dict, scripts: dict, pm: str, x: str) -> str | None:
    if "prisma" in deps or "@prisma/client" in deps:
        schemas = _prisma_schemas(repo)
        migrations = any((s.parent / "migrations").is_dir() for s in schemas)
        apply = "migrate deploy" if migrations else "db push --skip-generate --accept-data-loss"
        return f"{x} prisma generate && {x} prisma {apply}"
    name = next((n for n in MIGRATE_SCRIPTS if n in scripts), None)
    return f"{pm} run {name}" if name else None


def _node(repo: Path) -> Commands:
    try:
        pkg = json.loads(_read(repo / "package.json"))
    except ValueError:
        pkg = {}
    if not isinstance(pkg, dict):
        pkg = {}
    deps = _deps(pkg)
    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    pnpm = _is_pnpm(repo, pkg)
    if pnpm:
        # CI=1: no prompt to purge a node_modules another tool made
        pm, x = f"{COREPACK} pnpm", f"{COREPACK} pnpm exec"
        install = (f"{PNPM_READY} && ( CI=1 {pm} install --frozen-lockfile "
                   f"|| CI=1 {pm} install --no-frozen-lockfile )")
    else:
        pm, x = "npm", "npx"
        install = "npm ci" if (repo / "package-lock.json").exists() else "npm install"
    report: str | None = None
    if "vitest" in deps:
        test = f"CI=1 {x} vitest run --reporter=default --reporter=junit --outputFile={JUNIT}"
        report = JUNIT
    elif "jest" in deps and pnpm:
        test = ("JEST_JUNIT_OUTPUT_DIR=.autominds CI=1 " + x + " jest --ci --forceExit "
                f'--reporters=default --reporters="$PWD/{JEST_TOOLS}/node_modules/jest-junit"')
        install += f" && npm install --silent --no-save --prefix {JEST_TOOLS} jest-junit"
        report = JUNIT
    elif "jest" in deps:
        test = ("JEST_JUNIT_OUTPUT_DIR=.autominds CI=1 npx jest --ci --forceExit "
                "--reporters=default --reporters=jest-junit")
        install += " && npm install --no-save --silent jest-junit"
        report = JUNIT
    else:
        test = f"CI=1 {pm} test" + ("" if pnpm else " --silent")
    postgres = needs_postgres(repo)
    return Commands(
        stack="node", install=install, test=test,
        lint=f"{pm} run lint" if "lint" in scripts else None,
        build=f"{pm} run build" if "build" in scripts else None,
        run=f"{pm} start" if "start" in scripts else None,
        port=_detect_port(repo, 3000), test_report=report,
        typecheck=_node_typecheck(repo, deps, scripts, pm, x),
        setup=_node_setup(repo, deps, scripts, pm, x) if postgres else None,
        services=["postgres"] if postgres else [],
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
