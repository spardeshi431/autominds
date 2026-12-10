import json

from autominds.db import now_iso
from autominds.llm import LLMOutputError
from autominds.stations.reporter import run_report


def _seed(ctx):
    for i, (agent, model, p, c, cost) in enumerate(
            [("developer", "m-a", 100, 50, 0.01), ("developer", "m-b", 200, 25, 0.02),
             ("reviewer", "m-a", 7, 3, 0.005)]):
        ctx.db.insert("llm_calls", run_id=ctx.run_id, agent=agent, model_key=model,
                      prompt_tokens=p, completion_tokens=c, cost_usd=cost, status="ok", ts_start=now_iso())
    ctx.db.insert("change_requests", run_id=ctx.run_id, text="add dark mode", source="api",
                  status="pending", received_at=now_iso())
    ctx.db.insert("change_requests", run_id=ctx.run_id, text="bad one", source="api",
                  status="failed", received_at=now_iso())
    ctx.db.insert("test_runs", run_id=ctx.run_id, phase="baseline", passed=2, failed=0, errors=0,
                  skipped=0, total=2, failing_json="[]", parsed_from="junit", ts=now_iso())
    ctx.db.insert("test_runs", run_id=ctx.run_id, phase="final", passed=5, failed=1, errors=0,
                  skipped=0, total=6, failing_json="[]", parsed_from="junit", ts=now_iso())
    ctx.db.insert("tasks", run_id=ctx.run_id, id=1, title="t1", kind="feature", status="merged",
                  attempts=1, review_rounds=0)
    ctx.db.insert("events", run_id=ctx.run_id, ts=now_iso(), actor="orchestrator", type="decision",
                  summary="chose sqlite", payload_json="{}")


def test_report_numbers_match_db(ctx_factory, db):
    ctx = ctx_factory({"reporter": ["The factory shipped it."]})
    _seed(ctx)
    path = run_report(ctx)
    text = path.read_text()
    assert path.name == "REPORT.md" and path == ctx.art_dir / "REPORT.md"
    total = ctx.db.one("SELECT SUM(prompt_tokens + completion_tokens) AS n FROM llm_calls")["n"]
    assert total == 385 and "Total tokens: 385" in text
    assert "Total cost (USD): 0.035000" in text
    for h in ("## Summary", "## Tasks", "## Tests", "## Acceptance", "## Commits",
              "## Tokens & Cost", "## Human inputs", "## Change requests", "## Decisions",
              "## Deploy", "## Timeline"):
        assert h in text
    assert "The factory shipped it." in text and "chose sqlite" in text
    assert "add dark mode" in text and "pending" in text and "bad one" in text
    assert "| baseline | 2 | 0 |" in text and "| final | 5 | 1 |" in text
    assert "m-a" in text and "reviewer" in text
    assert ctx.llm.calls[0]["agent"] == "reporter"
    assert ctx.llm.calls[0]["prompt_name"] == "reporter"
    assert {r["status"] for r in ctx.db.query("SELECT status FROM agent_state")} == {"idle"}


def test_report_survives_llm_failure(ctx_factory):
    ctx = ctx_factory({"reporter": [LLMOutputError("boom")]})
    assert "Summary unavailable." in run_report(ctx).read_text()


def test_report_trims_summary_words(ctx_factory):
    ctx = ctx_factory({"reporter": [" ".join(["w"] * 400)]})
    text = run_report(ctx).read_text()
    summary = text.split("## Summary")[1].split("## Tasks")[0].split()
    assert len(summary) <= 150


def test_report_reads_deploy_and_acceptance_artifacts(ctx_factory):
    ctx = ctx_factory({"reporter": ["ok"]})
    ctx.write_artifact("deploy.json", json.dumps({"method": "run_cmd", "url": "http://127.0.0.1:1",
                                                  "healthy": True, "detail": "up"}))
    text = run_report(ctx).read_text()
    assert "run_cmd" in text and "http://127.0.0.1:1" in text
