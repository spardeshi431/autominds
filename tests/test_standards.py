import json

from autominds.prompts import PROMPTS_DIR
from autominds.stations.standards import run_standards


def test_standards_condenses_and_caches(ctx_factory, tmp_path):
    doc = tmp_path / "brand-guidelines.md"
    doc.write_text("# Brand\nUse blue.\n")
    ctx = ctx_factory({"standards": ["1. Use blue."]})
    first = run_standards(ctx, [doc])
    second = run_standards(ctx, [doc])
    assert len(ctx.llm.calls) == 1
    assert first.checklist == second.checklist == "1. Use blue."
    assert [(s.topic, s.title) for s in first.skills] == [("ui", "brand-guidelines")]
    assert ctx.read_artifact("standards_checklist.md") == "1. Use blue."
    idx = json.loads(ctx.read_artifact("skills_index.json"))
    assert idx[0]["topic"] == "ui" and idx[0]["path"] == str(doc)
    assert any((ctx.cfg.factory.data_dir / "standards-cache").glob("*.md"))


def test_standards_topics(ctx_factory, tmp_path):
    names = {"rest-api.txt": "api", "testing-guide.md": "testing", "misc.md": "general"}
    docs = []
    for n in names:
        p = tmp_path / n
        p.write_text("text\n")
        docs.append(p)
    ctx = ctx_factory({"standards": ["1. x"]})
    res = run_standards(ctx, docs)
    assert {s.path.rsplit("/", 1)[-1]: s.topic for s in res.skills} == names


def test_standards_default_without_docs(ctx_factory):
    ctx = ctx_factory()
    res = run_standards(ctx, [])
    assert res.checklist == (PROMPTS_DIR / "default_standards.md").read_text()
    assert res.skills == []
    assert ctx.llm.calls == []


def test_standards_skips_unreadable_pdf(ctx_factory, tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"\x00\x01not a pdf\xff" * 20)
    good = tmp_path / "rules.md"
    good.write_text("# Rules\nBe nice.\n")
    ctx = ctx_factory({"standards": ["1. Be nice."]})
    res = run_standards(ctx, [bad, good])
    assert res.checklist == "1. Be nice."
    assert [s.title for s in res.skills] == ["rules"]
    errs = ctx.db.query("SELECT actor, payload_json FROM events WHERE type='error'")
    assert len(errs) == 1 and errs[0]["actor"] == "standards"
    assert "bad.pdf" in errs[0]["payload_json"]
