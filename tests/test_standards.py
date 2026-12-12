import json

from autominds.prompts import PROMPTS_DIR
from autominds.stations.standards import REPO_HEADING, run_standards


def test_standards_condenses_without_a_model(ctx_factory, tmp_path):
    doc = tmp_path / "brand-guidelines.md"
    doc.write_text("# Brand\nIntro text without rules.\n\n- Use blue.\n- Buttons must be round.\n")
    ctx = ctx_factory()
    res = run_standards(ctx, [doc])
    assert ctx.llm.calls == []  # deterministic: no model call
    assert "[brand-guidelines.md] Use blue." in res.checklist
    assert "[brand-guidelines.md] Buttons must be round." in res.checklist
    assert "Intro text" not in res.checklist
    assert "## Defaults" in res.checklist and "Never break, weaken or delete" in res.checklist
    assert [(s.topic, s.title) for s in res.skills] == [("ui", "brand-guidelines")]
    assert ctx.read_artifact("standards_checklist.md") == res.checklist
    idx = json.loads(ctx.read_artifact("skills_index.json"))
    assert idx[0]["topic"] == "ui" and idx[0]["path"] == str(doc)


def test_standards_put_repo_rules_first_and_dedupe(ctx_factory, tmp_path):
    ctx = ctx_factory()
    ctx.write_artifact("repo_rules.json", json.dumps([
        {"text": "Standard library only; no network code anywhere.", "source": "CLAUDE.md"},
        {"text": "Never break, weaken or delete existing tests.", "source": "AGENTS.md"}]))
    doc = tmp_path / "team.md"
    doc.write_text("1. Never break, weaken or delete existing tests.\n2. Log in JSON.\n")
    res = run_standards(ctx, [doc])
    lines = res.checklist.splitlines()
    assert lines[2] == f"## {REPO_HEADING}"
    assert lines[3] == "1. [CLAUDE.md] Standard library only; no network code anywhere."
    assert res.checklist.count("Never break, weaken or delete existing tests") == 1
    assert "[team.md] Log in JSON." in res.checklist
    numbers = [int(ln.split(".")[0]) for ln in lines if ln[:1].isdigit()]
    assert numbers == list(range(1, len(numbers) + 1))  # numbered across the sections


def test_standards_topics(ctx_factory, tmp_path):
    names = {"rest-api.txt": "api", "testing-guide.md": "testing", "misc.md": "general"}
    docs = []
    for n in names:
        p = tmp_path / n
        p.write_text("text\n")
        docs.append(p)
    ctx = ctx_factory()
    res = run_standards(ctx, docs)
    assert {s.path.rsplit("/", 1)[-1]: s.topic for s in res.skills} == names


def test_standards_default_without_docs_or_repo_rules(ctx_factory):
    ctx = ctx_factory()
    res = run_standards(ctx, [])
    assert res.checklist == (PROMPTS_DIR / "default_standards.md").read_text()
    assert res.skills == []
    assert ctx.llm.calls == []


def test_standards_skips_unreadable_pdf(ctx_factory, tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"\x00\x01not a pdf\xff" * 20)
    good = tmp_path / "rules.md"
    good.write_text("# Rules\n- Be nice.\n")
    ctx = ctx_factory()
    res = run_standards(ctx, [bad, good])
    assert "[rules.md] Be nice." in res.checklist
    assert [s.title for s in res.skills] == ["rules"]
    errs = ctx.db.query("SELECT actor, payload_json FROM events WHERE type='error'")
    assert len(errs) == 1 and errs[0]["actor"] == "standards"
    assert "bad.pdf" in errs[0]["payload_json"]


def test_standards_rules_are_capped(ctx_factory, tmp_path):
    """Several large docs keep the checklist short; every doc keeps a share."""
    from autominds.stations import standards
    docs = []
    for i in range(5):
        p = tmp_path / f"doc{i}.md"
        p.write_text(f"# Doc {i}\n" + "".join(f"- rule {i}.{n} must hold\n" for n in range(100)))
        docs.append(p)
    ctx = ctx_factory()
    res = run_standards(ctx, docs)
    uploaded = [ln for ln in res.checklist.splitlines() if "[doc" in ln]
    assert len(uploaded) == standards.MAX_DOC_RULES
    assert all(f"[doc{i}.md]" in res.checklist for i in range(5))
