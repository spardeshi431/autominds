"""Cheap symbol map of a repo: regex symbols per language, no parsing, no model calls.

Besides source symbols it lists web assets and templates (no symbols), Go `//go:embed`
patterns, entrypoints (main packages, `__main__` scripts, package.json bins), servers (code
that starts listening), CLI subcommands and HTTP routes, all found by regex.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from pydantic import BaseModel, Field

from autominds.workspace.testdiff import is_test_file

MAX_FILE_BYTES = 512_000
SKIP_DIRS = {".git", "node_modules", ".venv", "dist", "build", "target", ".autominds",
             "vendor", "__pycache__", ".next", ".nuxt", "coverage"}

_LANG = {".py": "py", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "ts",
         ".tsx": "ts", ".java": "java", ".kt": "kotlin", ".go": "go", ".rb": "ruby",
         ".rs": "rust", ".vue": "vue", ".svelte": "svelte"}
# listed without symbols: the frontend and template files a task may need to touch
ASSET_LANG = {".html": "html", ".htm": "html", ".css": "css", ".scss": "css", ".sass": "css",
              ".less": "css", ".tmpl": "tmpl", ".gohtml": "tmpl", ".tpl": "tmpl",
              ".jinja": "tmpl", ".jinja2": "tmpl", ".j2": "tmpl", ".hbs": "tmpl",
              ".ejs": "tmpl", ".erb": "tmpl", ".mustache": "tmpl"}
_JS = [r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)",
       r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(\w+)",
       r"^\s*export\s+const\s+(\w+)"]
_PATTERNS = {
    "py": [r"^\s*(?:async\s+)?def\s+(\w+)", r"^\s*class\s+(\w+)"],
    "js": _JS,
    "ts": _JS,
    "vue": _JS,
    "svelte": _JS,
    "java": [
        (r"^\s*(?:public\s+|protected\s+|private\s+|abstract\s+|final\s+|static\s+)*"
         r"(?:class|interface|enum|record)\s+(\w+)"),
        (r"^\s*(?:public|protected|private)\s+(?:static\s+|final\s+|abstract\s+|synchronized\s+)*"
         r"[\w<>\[\],.? ]+?\s+(\w+)\s*\("),
    ],
    "kotlin": [r"^\s*(?:\w+\s+)*(?:class|interface|object)\s+(\w+)", r"^\s*(?:\w+\s+)*fun\s+(\w+)"],
    "go": [r"^func\s+(?:\([^)]*\)\s*)?(\w+)", r"^type\s+(\w+)"],
    "ruby": [r"^\s*def\s+(?:self\.)?(\w+)", r"^\s*(?:class|module)\s+(\w+)"],
    "rust": [r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+(\w+)",
             r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+(\w+)"],
}
_COMPILED = {lang: [re.compile(p, re.MULTILINE) for p in pats] for lang, pats in _PATTERNS.items()}

_SUB = r"([a-z][\w-]{1,30})"
# CLI subcommand declarations: cobra/urfave/kong-style struct fields, flag.NewFlagSet, argparse,
# click/typer, commander/yargs, picocli
_SUBCOMMANDS = {
    "go": [rf"\b(?:Use|Name)\s*:\s*\"{_SUB}[\s\"]", rf"flag\.NewFlagSet\(\s*\"{_SUB}\""],
    "py": [rf"add_parser\(\s*[\"']{_SUB}[\"']",
           rf"@\w+\.command\(\s*(?:name\s*=\s*)?[\"']{_SUB}[\"']",
           r"@\w+\.command\(\s*\)\s*\n(?:\s*@.*\n)*\s*(?:async\s+)?def\s+([a-z]\w*)"],
    "js": [rf"\.command\(\s*[\"'`]{_SUB}"],
    "ts": [rf"\.command\(\s*[\"'`]{_SUB}"],
    "java": [rf"@Command\(\s*name\s*=\s*\"{_SUB}\""],
}
_ROUTE = r"([\"'`])((?:[A-Z]+ )?/[^\"'`\s]*)\1"
_ROUTES = {
    "go": [rf"\.(?:HandleFunc|Handle|GET|POST|PUT|PATCH|DELETE|Get|Post|Put|Patch|Delete)"
           rf"\(\s*{_ROUTE}"],
    "py": [rf"@\w+\.(?:get|post|put|patch|delete|route|api_route|websocket)\(\s*{_ROUTE}",
           r"\b(?:path|re_path)\(\s*[\"']([^\"']*)[\"']"],
    "js": [rf"\b(?:app|router|server|fastify)\.(?:get|post|put|patch|delete|all|use)"
           rf"\(\s*{_ROUTE}"],
    "java": [rf"@(?:Get|Post|Put|Patch|Delete|Request)Mapping\(\s*(?:value\s*=\s*|path\s*=\s*)?"
             rf"{_ROUTE}"],
}
_ROUTES["ts"] = _ROUTES["js"]
_SERVER = re.compile(r"\bListenAndServe(?:TLS)?\(|\bhttp\.Serve\(|\buvicorn\.run\(|\bapp\.run\("
                     r"|\.listen\(\s*(?:\d|port|PORT|process\.env)|SpringApplication\.run\("
                     r"|\bserve_forever\(|\bweb\.run_app\(|\bmake_server\(")
_EMBED = re.compile(r"^//go:embed\s+(.+)$", re.MULTILINE)
_GO_MAIN = re.compile(r"^package\s+main\b", re.MULTILINE)
_PY_MAIN = re.compile(r"^if\s+__name__\s*==\s*[\"']__main__[\"']", re.MULTILINE)
_GO_CLI = re.compile(r"Command\b|cobra|urfave|kingpin|flag\.NewFlagSet")
_COMPILED_SUB = {k: [re.compile(p, re.MULTILINE) for p in v] for k, v in _SUBCOMMANDS.items()}
_COMPILED_ROUTES = {k: [re.compile(p, re.MULTILINE) for p in v] for k, v in _ROUTES.items()}


class FileEntry(BaseModel):
    path: str
    lang: str
    lines: int
    symbols: list[str]


class RepoMap(BaseModel):
    files: list[FileEntry]
    # all optional so that repo_map.json files written before they existed still load
    entrypoints: list[str] = Field(default_factory=list)  # "cmd/x/main.go (go main)"
    servers: list[str] = Field(default_factory=list)  # files that start listening
    subcommands: dict[str, list[str]] = Field(default_factory=dict)  # name -> files
    routes: dict[str, list[str]] = Field(default_factory=dict)  # route -> files
    embeds: list[str] = Field(default_factory=list)  # "internal/web: static/*"

    def render(self, budget_chars: int = 12000) -> str:
        out: list[str] = []
        used = 0
        for f in self.files:
            line = f"{f.path} ({f.lang}, {f.lines}L): {', '.join(f.symbols)}".rstrip(": ")
            if used + len(line) + 1 > budget_chars:
                break
            out.append(line)
            used += len(line) + 1
        return "\n".join(out)

    def relevant(self, terms: list[str], k: int = 8) -> list[str]:
        """Paths ranked by how often the terms hit the path or its symbols."""
        words = [t.lower() for t in terms if t]
        scored: list[tuple[int, str]] = []
        for f in self.files:
            path = f.path.lower()
            syms = [s.lower() for s in f.symbols]
            score = sum(2 * (w in path) + 4 * (w in syms) + sum(w in s for s in syms) for w in words)
            if score:
                scored.append((-score, f.path))
        return [p for _, p in sorted(scored)[:k]]

    def assets(self) -> list[str]:
        """Web asset, template and component files (html, css, templates, vue, svelte, jsx)."""
        return [f.path for f in self.files
                if f.lang in set(ASSET_LANG.values()) | {"vue", "svelte"}
                or f.path.endswith((".jsx", ".tsx"))]


def _symbols(lang: str, text: str) -> list[str]:
    found: dict[str, None] = {}
    for rx in _COMPILED.get(lang, []):
        for m in rx.finditer(text):
            found.setdefault(m.group(1))
    return list(found)


def _lang(name: str) -> str | None:
    if ".min." in name:  # vendored, minified bundles say nothing about the repo
        return None
    suffix = Path(name).suffix.lower()
    return _LANG.get(suffix) or ASSET_LANG.get(suffix)


def _source_files(repo: Path) -> list[Path]:
    found: list[Path] = []
    for root, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        found += [Path(root) / n for n in filenames if _lang(n)]
    return sorted(found)


def _add(index: dict[str, list[str]], key: str, path: str) -> None:
    paths = index.setdefault(key, [])
    if path not in paths:
        paths.append(path)


def _scan(rm: RepoMap, rel: str, lang: str, text: str) -> None:
    """Entrypoints, servers, subcommands, routes and embeds of one source file."""
    if lang == "go":
        if _GO_MAIN.search(text) and re.search(r"^func\s+main\(", text, re.MULTILINE):
            rm.entrypoints.append(f"{rel} (go main)")
        folder = rel.rsplit("/", 1)[0] if "/" in rel else "."
        rm.embeds += [f"{folder}: {m.group(1).strip()}" for m in _EMBED.finditer(text)]
    elif lang == "py" and _PY_MAIN.search(text):
        rm.entrypoints.append(f"{rel} (__main__)")
    if is_test_file(rel):  # test fixtures declare commands and routes that do not exist
        return
    if _SERVER.search(text):
        rm.servers.append(rel)
    # in Go, `Name: "x"` declares a command only in code that builds commands
    if lang != "go" or _GO_CLI.search(text):
        for rx in _COMPILED_SUB.get(lang, []):
            for m in rx.finditer(text):
                _add(rm.subcommands, m.group(1), rel)
    for rx in _COMPILED_ROUTES.get(lang, []):
        for m in rx.finditer(text):
            route = m.group(m.lastindex)
            if route.startswith("/") or " /" in route or lang == "py":
                _add(rm.routes, route or "/", rel)


def _package_bins(repo: Path, rm: RepoMap) -> None:
    for pkg in sorted(repo.glob("*/package.json")) + [repo / "package.json"]:
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        base = pkg.parent.relative_to(repo).as_posix()
        prefix = "" if base == "." else f"{base}/"
        bins = data.get("bin")
        bins = {data.get("name", "bin"): bins} if isinstance(bins, str) else bins or {}
        for name, path in bins.items() if isinstance(bins, dict) else []:
            rm.entrypoints.append(f"{prefix}{str(path).lstrip('./')} (npm bin {name})")
        if isinstance(data.get("main"), str):
            rm.entrypoints.append(f"{prefix}{data['main'].lstrip('./')} (package.json main)")


def build_repo_map(repo: Path, max_files: int = 400) -> RepoMap:
    """Files over MAX_FILE_BYTES are listed with no symbols and lines=0; unreadable files are skipped."""
    repo = Path(repo)
    rm = RepoMap(files=[])
    for p in _source_files(repo)[:max_files]:
        lang = _lang(p.name)
        rel = p.relative_to(repo).as_posix()
        try:
            if p.stat().st_size > MAX_FILE_BYTES:
                rm.files.append(FileEntry(path=rel, lang=lang, lines=0, symbols=[]))
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rm.files.append(FileEntry(path=rel, lang=lang, lines=len(text.splitlines()),
                                  symbols=_symbols(lang, text)))
        if lang in _PATTERNS:
            _scan(rm, rel, lang, text)
    _package_bins(repo, rm)
    return rm


_GO_PORT = re.compile(r"\"(?:localhost|127\.0\.0\.1|0\.0\.0\.0)?:(\d{2,5})\"")


def go_cli_facts(repo: Path) -> tuple[set[str], list[str], set[str], int | None]:
    """(CLI subcommand names, main packages as `./cmd/x` or `.`, the main packages that start a
    server themselves, the first `":port"` literal of a serving file) of a Go repo."""
    repo = Path(repo)
    subs: set[str] = set()
    mains: list[str] = []
    serving: set[str] = set()
    port: int | None = None
    for p in _source_files(repo):
        rel = p.relative_to(repo).as_posix()
        if p.suffix != ".go" or is_test_file(rel):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        pkg = "./" + rel.rsplit("/", 1)[0] if "/" in rel else "."
        is_main = bool(_GO_MAIN.search(text))
        if is_main and pkg not in mains:
            mains.append(pkg)
        if _GO_CLI.search(text):
            subs.update(m.group(1) for rx in _COMPILED_SUB["go"] for m in rx.finditer(text))
        if _SERVER.search(text) or "Addr" in text:
            if is_main and _SERVER.search(text):
                serving.add(pkg)
            m = _GO_PORT.search(text)
            if m and port is None:
                port = int(m.group(1))
    return subs, mains, serving, port
