from autominds.workspace.detect import Commands
from autominds.workspace.repodocs import (
    CONTEXT_MAX,
    Rule,
    build_context,
    extract_rules,
    find_docs,
    units,
)
from autominds.workspace.repomap import RepoMap


def _write(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def test_find_docs_ranks_agent_files_first_and_skips_dependency_lists(tmp_path):
    _write(tmp_path, {
        "README.md": "# Tool\n", "CLAUDE.md": "# Rules\n", "AGENTS.md": "# Agents\n",
        "requirements.txt": "flask\n", "requirement.md": "# Reqs\n## Goals\n## Non-goals\n",
        "specs/core/spec.md": "# Core\n", "docs/guide.md": "# Guide\n",
        "pkg/sub/CLAUDE.md": "# Nested\n", "src/notes.md": "# not a doc\n",
        "node_modules/x/README.md": "# vendored\n", ".github/copilot-instructions.md": "# Copilot\n",
    })
    docs = find_docs(tmp_path)
    assert [(d.path, d.kind) for d, _ in docs] == [
        ("AGENTS.md", "agent"), ("CLAUDE.md", "agent"),
        (".github/copilot-instructions.md", "agent"), ("pkg/sub/CLAUDE.md", "agent"),
        ("README.md", "readme"), ("requirement.md", "requirements"),
        ("specs/core/spec.md", "spec"), ("docs/guide.md", "doc")]
    req = next(d for d, _ in docs if d.path == "requirement.md")
    assert req.title == "Reqs" and req.headings == ["Goals", "Non-goals"]


def test_units_join_wrapped_lines_and_skip_code():
    text = ("Intro line one\ncontinues here. Second sentence.\n\n- item one\n  wrapped\n"
            "```\n- not a rule in code\n```\n| FR-1 | MUST do x |\n|---|---|\n# Heading\n")
    assert units(text) == [("Intro line one continues here.", False),
                           ("Second sentence.", False), ("item one wrapped", True),
                           ("FR-1: MUST do x", True)]


def test_extract_rules_keeps_agent_rules_whole_and_strong_rules_elsewhere(tmp_path):
    _write(tmp_path, {
        "CLAUDE.md": "# x\n* Standard library only; no network code anywhere in the binary.\n"
                     "* Run `go test ./...` before you finish.\n\n**Never send email.** Never "
                     "call `send`\nor any other tool that sends.\n",
        "README.md": "# x\nIt reads notes. It never sends email.\nUse it daily.\n",
        "requirement.md": "| FR-1 | The CLI MUST list items. |\n| FR-2 | The CLI MUST NOT "
                          "contain code that sends email. |\n",
    })
    rules = extract_rules(find_docs(tmp_path))
    assert [(r.source, r.text) for r in rules] == [
        ("CLAUDE.md", "Standard library only; no network code anywhere in the binary."),
        ("CLAUDE.md", "**Never send email.** Never call `send` or any other tool that sends."),
        ("README.md", "It never sends email."),
        ("requirement.md", "FR-2: The CLI MUST NOT contain code that sends email.")]


def test_build_context_never_drops_rules_and_respects_the_cap():
    rules = [Rule(text=f"rule {i}: never do thing {i}", source="CLAUDE.md") for i in range(40)]
    rm = RepoMap(files=[], entrypoints=["cmd/x/main.go (go main)"],
                 subcommands={"ingest": ["internal/ingest/command.go"]},
                 routes={"/api/items": ["server.go"]})
    commands = Commands(stack="go", test="go test ./...", lint="go vet ./...")
    out = build_context(commands, rm, rules, [], "overview " * 5000, greenfield=False)
    assert len(out) <= CONTEXT_MAX
    assert all(f"rule {i}: never do thing {i}" in out for i in range(40))
    assert "`ingest` (internal/ingest/command.go)" in out and "`/api/items`" in out
    assert "lint: `go vet ./...`" in out and "run: (none detected)" in out
    assert "Entrypoints: cmd/x/main.go (go main)" in out
    assert "(truncated)" in out  # the overview gave way


def test_build_context_for_an_empty_repo():
    out = build_context(Commands(stack="unknown"), RepoMap(files=[]), [], [], "", greenfield=True)
    assert "greenfield" in out and "- (none found)" in out and "(no docs found)" in out
