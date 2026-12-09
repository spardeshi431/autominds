"""Cheap symbol map of a repo: regex symbols per language, no parsing, no model calls."""
from __future__ import annotations

import os
import re
from pathlib import Path

from pydantic import BaseModel

MAX_FILE_BYTES = 512_000
SKIP_DIRS = {".git", "node_modules", ".venv", "dist", "build", "target", ".autominds"}

_LANG = {".py": "py", ".js": "js", ".jsx": "js", ".mjs": "js", ".ts": "ts", ".tsx": "ts",
         ".java": "java", ".go": "go"}
_JS = [r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)",
       r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(\w+)",
       r"^\s*export\s+const\s+(\w+)"]
_PATTERNS = {
    "py": [r"^\s*(?:async\s+)?def\s+(\w+)", r"^\s*class\s+(\w+)"],
    "js": _JS,
    "ts": _JS,
    "java": [
        (r"^\s*(?:public\s+|protected\s+|private\s+|abstract\s+|final\s+|static\s+)*"
         r"(?:class|interface|enum|record)\s+(\w+)"),
        (r"^\s*(?:public|protected|private)\s+(?:static\s+|final\s+|abstract\s+|synchronized\s+)*"
         r"[\w<>\[\],.? ]+?\s+(\w+)\s*\("),
    ],
    "go": [r"^func\s+(?:\([^)]*\)\s*)?(\w+)", r"^type\s+(\w+)"],
}
_COMPILED = {lang: [re.compile(p, re.MULTILINE) for p in pats] for lang, pats in _PATTERNS.items()}


class FileEntry(BaseModel):
    path: str
    lang: str
    lines: int
    symbols: list[str]


class RepoMap(BaseModel):
    files: list[FileEntry]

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


def _symbols(lang: str, text: str) -> list[str]:
    found: dict[str, None] = {}
    for rx in _COMPILED[lang]:
        for m in rx.finditer(text):
            found.setdefault(m.group(1))
    return list(found)


def _source_files(repo: Path) -> list[Path]:
    found: list[Path] = []
    for root, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        found += [Path(root) / n for n in filenames if Path(n).suffix in _LANG]
    return sorted(found)


def build_repo_map(repo: Path, max_files: int = 400) -> RepoMap:
    """Files over MAX_FILE_BYTES are listed with no symbols and lines=0; unreadable files are skipped."""
    repo = Path(repo)
    entries = []
    for p in _source_files(repo)[:max_files]:
        lang = _LANG[p.suffix]
        rel = p.relative_to(repo).as_posix()
        try:
            if p.stat().st_size > MAX_FILE_BYTES:
                entries.append(FileEntry(path=rel, lang=lang, lines=0, symbols=[]))
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        entries.append(FileEntry(path=rel, lang=lang, lines=len(text.splitlines()),
                                 symbols=_symbols(lang, text)))
    return RepoMap(files=entries)
