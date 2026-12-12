"""The repo's own documents: agent instructions, README, requirements, specs and docs.

Pure and deterministic (no model calls): finds the documents, ranks them, pulls out the rules
and invariants they state verbatim (MUST / NEVER / "no X" lines), summarises their headings, and
assembles the structured `context.md` the analyst and planner read.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from pydantic import BaseModel

from autominds.workspace.detect import Commands
from autominds.workspace.repomap import SKIP_DIRS, RepoMap

AGENT_FILES = ("CLAUDE.md", "AGENTS.md", "AGENT.md", "GEMINI.md", ".cursorrules",
               ".windsurfrules", "CONTRIBUTING.md", ".github/copilot-instructions.md")
AGENT_NAMES = {Path(n).name.lower() for n in AGENT_FILES}
DOC_DIRS = ("docs", "doc", "specs", "spec", "design", "adr", "rfcs", "requirements")
DOC_EXT = {".md", ".markdown", ".rst", ".txt", ".adoc", ".mdc"}
_REQ_NAME = re.compile(r"^(?:requirements?|reqs|prd|spec|specification|design|architecture)"
                       r"[\w.-]*\.(?:md|markdown|rst|adoc)$", re.IGNORECASE)
KIND_RANK = {"agent": 0, "readme": 1, "requirements": 2, "spec": 3, "doc": 4}
MAX_DOCS = 60
MAX_DOC_BYTES = 400_000
NESTED_AGENT_DEPTH = 3

RULES_PER_DOC = 15  # from non-agent docs: their strongest rules only
MAX_OTHER_RULES = 40
MAX_RULE_CHARS = 400
CONTEXT_MAX = 12_000
RULES_MAX = 7_000  # the invariants section of context.md; repo_rules.md has every rule

# a rule in an agent-instruction file: any normative word
_RULE_ANY = re.compile(
    r"\b(?:MUST|SHALL|SHOULD|NEVER|ALWAYS|REQUIRED|DO NOT|DON'T)\b"
    r"|\b(?:[Mm]ust|[Nn]ever|[Aa]lways|[Oo]nly|[Aa]void|[Dd]o not|[Dd]on't|[Ff]orbidden"
    r"|[Pp]rohibited|[Rr]equired|[Ss]hould(?: not)?)\b")
# a rule elsewhere: a prohibition or a hard "no X" constraint
_RULE_STRONG = re.compile(
    r"\b(?:MUST NOT|SHALL NOT|NEVER|DO NOT|DON'T)\b|\b(?:[Nn]ever|must not|do not|don't)\b"
    r"|\b(?:[Nn]o|[Nn]ot any|[Ww]ithout)\s+(?:[\w/-]+\s+){0,2}(?:code|calls?|access|dependenc\w*"
    r"|librar\w*|packages?|network\w*|frameworks?|servers?|database\w*|globals?|cgo)\b"
    r"|\b[\w-]+ library only\b|\bonly (?:the )?standard library\b")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_HEADING = re.compile(r"^\s*#{1,6}\s+(.*?)\s*#*\s*$")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[*_`\"(\[A-Z])")


class RepoDoc(BaseModel):
    path: str
    kind: str  # agent | readme | requirements | spec | doc
    chars: int
    title: str = ""
    headings: list[str] = []


class Rule(BaseModel):
    text: str
    source: str


def _read(p: Path) -> str:
    try:
        if p.stat().st_size > MAX_DOC_BYTES:
            return p.read_bytes()[:MAX_DOC_BYTES].decode("utf-8", errors="replace")
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _kind(rel: str) -> str | None:
    p = Path(rel)
    name = p.name.lower()
    if name in AGENT_NAMES or rel in AGENT_FILES or p.parent.as_posix().startswith(".cursor/rules"):
        return "agent"
    if p.suffix.lower() not in DOC_EXT:
        return None
    top = p.parts[0].lower() if len(p.parts) > 1 else ""
    if len(p.parts) == 1 and name.startswith("readme"):
        return "readme"
    if len(p.parts) == 1 and _REQ_NAME.match(name):
        return "requirements"
    if top in {"specs", "spec", "requirements", "rfcs", "adr", "design"}:
        return "spec"
    if top in {"docs", "doc"}:
        return "doc"
    return None


def find_docs(repo: Path) -> list[tuple[RepoDoc, str]]:
    """The repo's documents with their text, ranked: agent instructions, README, requirements,
    specs, then other docs; shallower and shorter-named first within a kind."""
    repo = Path(repo)
    found: list[tuple[RepoDoc, str]] = []
    for root, dirnames, filenames in os.walk(repo):
        rel_root = Path(root).relative_to(repo)
        depth = len(rel_root.parts)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and (
            depth > 0 or not d.startswith(".") or d in {".github", ".cursor"}))
        if depth >= 1 and rel_root.parts[0].lower() not in (*DOC_DIRS, ".github", ".cursor"):
            # outside the doc folders only nested agent files count (a package's CLAUDE.md)
            if depth > NESTED_AGENT_DEPTH:
                dirnames[:] = []
            filenames = [n for n in filenames if n.lower() in AGENT_NAMES]
        for n in filenames:
            rel = (rel_root / n).as_posix()
            kind = _kind(rel)
            if kind is None:
                continue
            text = _read(repo / rel)
            if not text.strip():
                continue
            found.append((_describe(rel, kind, text), text))
    found.sort(key=lambda d: (KIND_RANK[d[0].kind], d[0].path.count("/"), d[0].path))
    return found[:MAX_DOCS]


def _describe(rel: str, kind: str, text: str) -> RepoDoc:
    heads = [m.group(1) for ln in _lines(text) if (m := _HEADING.match(ln))]
    return RepoDoc(path=rel, kind=kind, chars=len(text), title=heads[0] if heads else "",
                   headings=heads[1:9])


def _lines(text: str):
    """Lines outside fenced code blocks."""
    fenced = False
    for ln in text.splitlines():
        if ln.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if not fenced:
            yield ln


def units(text: str) -> list[tuple[str, bool]]:
    """(text, is_item): bullet items and table rows (is_item) and paragraph sentences, each
    joined across wrapped lines; headings and code blocks are left out."""
    out: list[tuple[str, bool]] = []
    cur: list[str] = []
    para = False

    def flush() -> None:
        nonlocal cur, para
        if cur:
            joined = " ".join(s.strip() for s in cur).strip()
            if para:
                out.extend((u, False) for u in _SENTENCE.split(joined))
            else:
                out.append((joined, True))
        cur, para = [], False

    for ln in _lines(text):
        s = ln.strip()
        if not s or _HEADING.match(ln) or set(s) <= set("|-:= "):
            flush()
        elif s.startswith("|"):
            flush()
            cells = [c.strip() for c in s.strip("|").split("|") if c.strip()]
            if cells:
                head = cells[0]
                out.append((f"{head}: {' '.join(cells[1:])}"
                            if len(cells) > 1 and len(head) <= 24 else " ".join(cells), True))
        elif m := _BULLET.match(ln):
            flush()
            cur = [m.group(1)]
        else:
            if not cur:
                para = True
            cur.append(s.lstrip("> "))
    flush()
    return out


def normative(text: str, strict: bool = False) -> bool:
    """A rule: any normative word, or with `strict` only a prohibition or "no X" constraint."""
    return bool((_RULE_STRONG if strict else _RULE_ANY).search(text))


def clean(unit: str) -> str:
    text = re.sub(r"\s+", " ", unit).strip()
    return text if len(text) <= MAX_RULE_CHARS else text[:MAX_RULE_CHARS - 1].rstrip() + "…"


def norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def extract_rules(docs: list[tuple[RepoDoc, str]]) -> list[Rule]:
    """Verbatim rules: every normative line of the agent-instruction files, then the strongest
    (prohibitions and "no X" constraints) of the README, requirements, specs and docs."""
    rules: list[Rule] = []
    seen: set[str] = set()
    other = 0
    for doc, text in docs:
        strict = doc.kind != "agent"
        taken = 0
        for unit, _ in units(text):
            if not normative(unit, strict) or len(unit) < 12:
                continue
            key = norm(unit)
            if key in seen:
                continue
            if strict and (taken >= RULES_PER_DOC or other >= MAX_OTHER_RULES):
                break
            seen.add(key)
            rules.append(Rule(text=clean(unit), source=doc.path))
            if strict:
                taken += 1
                other += 1
    return rules


def rules_markdown(rules: list[Rule]) -> str:
    out = ["# Repo rules and invariants", "",
           "Quoted verbatim from the repo's own documents (agent instructions first). Every change "
           "must keep them, unless the spec records a human decision that overrides one.", ""]
    out += [f"- [{r.source}] {r.text}" for r in rules] or ["- (none found)"]
    return "\n".join(out) + "\n"


def docs_summary(docs: list[tuple[RepoDoc, str]]) -> str:
    lines = []
    for d, _ in docs:
        heads = f" — sections: {'; '.join(d.headings)}" if d.headings else ""
        title = f" \"{d.title}\"" if d.title else ""
        lines.append(f"- `{d.path}` ({d.kind}, {d.chars // 1000 or '<1'}k chars){title}{heads}")
    return "\n".join(lines) or "(no docs found)"


def _short(items: list[str], n: int) -> str:
    more = f", … (+{len(items) - n})" if len(items) > n else ""
    return ", ".join(items[:n]) + more


def stack_section(commands: Commands, repo_map: RepoMap, greenfield: bool) -> str:
    stacks = [commands.stack, *(f"{c.stack} in `{c.dir}/`" if c.dir != "." else c.stack
                                for c in commands.components)]
    out = [f"- Stack: {', '.join(stacks)}" + (" (greenfield: empty repo)" if greenfield else "")]
    if repo_map.entrypoints:
        out.append(f"- Entrypoints: {_short(repo_map.entrypoints, 8)}")
    if repo_map.servers:
        out.append(f"- Code that starts a server: {_short(repo_map.servers, 8)}")
    assets = repo_map.assets()
    if assets:
        dirs = sorted({a.rsplit('/', 1)[0] if '/' in a else '.' for a in assets})
        out.append(f"- Web assets/templates: {len(assets)} files in {_short(dirs, 8)}")
    else:
        out.append("- Web assets/templates: none")
    if repo_map.embeds:
        out.append(f"- Go embeds: {_short(repo_map.embeds, 6)}")
    return "\n".join(out)


def commands_section(commands: Commands) -> str:
    out = []
    for comp in [commands, *commands.components]:
        where = "" if getattr(comp, "dir", ".") == "." else f" ({comp.dir}/)"
        out.append(f"- {comp.stack}{where}:")
        for key in ("install", "build", "test", "lint", "run"):
            val = getattr(comp, key)
            out.append(f"  - {key}: `{val}`" if val else f"  - {key}: (none detected)")
    if commands.port:
        out.append(f"- port: {commands.port}")
    return "\n".join(out)


def features_section(repo_map: RepoMap) -> str:
    out = []
    if repo_map.subcommands:
        subs = [f"`{k}` ({v[0]})" for k, v in repo_map.subcommands.items()]
        out.append(f"- CLI subcommands: {_short(subs, 20)}")
    if repo_map.routes:
        out.append(f"- HTTP routes: {_short([f'`{r}`' for r in repo_map.routes], 30)}")
    return "\n".join(out) or "- (no CLI subcommands or HTTP routes found by the scan)"


def _fit(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    if budget < 40:
        return ""
    cut = text[:budget - 20]
    cut = cut[:cut.rfind("\n")] if "\n" in cut else cut
    return cut + "\n- … (truncated)"


def build_context(commands: Commands, repo_map: RepoMap, rules: list[Rule],
                  docs: list[tuple[RepoDoc, str]], overview: str, greenfield: bool,
                  max_chars: int = CONTEXT_MAX) -> str:
    """context.md: deterministic sections around the model's overview. The rules are kept
    whole (up to RULES_MAX); the docs summary, then the overview, then the features give way
    when the whole would exceed max_chars."""
    rules_body = "\n".join(f"- [{r.source}] {r.text}" for r in rules) or "- (none found)"
    rules_body = _fit(rules_body, RULES_MAX) + (
        "\n- (all rules: repo_rules.md)" if len(rules_body) > RULES_MAX else "")
    sections = [
        ("Stack & entrypoints", stack_section(commands, repo_map, greenfield), 3),
        ("How to build/test/run/lint", commands_section(commands), 4),
        ("Existing features/commands", features_section(repo_map), 2),
        ("Repo rules & invariants (verbatim; never break)", rules_body, 9),
        ("Key modules & overview", overview.strip() or "(no overview)", 1),
        ("Docs summary", docs_summary(docs), 0),
    ]
    fixed = len("# Repo context\n") + sum(len(t) + 6 for t, _, _ in sections)
    budget = max_chars - fixed - sum(len(b) for _, b, _ in sections)
    bodies = {t: b for t, b, _ in sections}
    for title, body, _ in sorted(sections, key=lambda s: s[2]):  # lowest priority gives first
        if budget >= 0:
            break
        if title.startswith("Repo rules"):
            continue
        keep = max(0, len(body) + budget)
        bodies[title] = _fit(body, keep) or "(omitted for space)"
        budget += len(body) - len(bodies[title])
    out = ["# Repo context"]
    for title, _, _ in sections:
        out += ["", f"## {title}", bodies[title]]
    return "\n".join(out) + "\n"
