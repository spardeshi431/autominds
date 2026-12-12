import json
import subprocess

from autominds.artifacts import ContractItem
from autominds.db import now_iso
from autominds.handin import (
    FACTORY_MD,
    LOGS_DIR,
    REDACTED,
    build_factory_md,
    hand_in,
    redact,
)
from autominds.workspace.testdiff import check_contract

SECRET = "nvapi-0123456789abcdefSECRET"


def _git(repo, *args) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          check=True).stdout


def _seed(ctx):
    rid = ctx.run_id
    request = {"messages": [{"role": "system", "content": "You are the developer."},
                            {"role": "user", "content": f"key {SECRET} and ghp_{'a' * 36}"}]}
    ctx.db.insert("llm_calls", run_id=rid, agent="developer", model_key="qwen3-coder-next",
                  provider="Therxai", ts_start=now_iso(), latency_ms=900, prompt_tokens=120,
                  completion_tokens=30, status="ok", request_json=json.dumps(request),
                  response_json='{"choices": []}', prompt_name="developer_brief")
    ctx.db.insert("tool_commands", run_id=rid, agent="gate", ts=now_iso(), cmd="pytest -q",
                  cwd=".", exit_code=0, duration_ms=50, timed_out=0,
                  output_tail="//npm.example.com/:_authToken=abc123def456ghi789")
    ctx.db.insert("tasks", run_id=rid, id=1, title="Add divide", kind="feature", status="merged",
                  attempts=1, review_rounds=1)
    ctx.db.insert("tasks", run_id=rid, id=2, title="Add modulo", kind="feature", status="blocked",
                  attempts=3, review_rounds=0, blocked_reason="tests kept failing")
    ctx.db.insert("test_runs", run_id=rid, phase="final", passed=7, failed=0, errors=0,
                  skipped=0, total=7, failing_json="[]", parsed_from="junit", ts=now_iso())
    ctx.db.insert("human_questions", run_id=rid, asked_by="analyst", question="Round or floor?",
                  status="answered", answer="floor", asked_at=now_iso(), answered_by="human")
    ctx.db.insert("change_requests", run_id=rid, text="Also support modulo", source="api",
                  status="applied", received_at=now_iso())
    ctx.bus.emit(rid, "decision", "planner", "chose two tasks: divide first")
    ctx.bus.emit(rid, "decision", "orchestrator", "final push", pushed=True)
    ctx.write_artifact("spec.json", json.dumps(
        {"assumptions": ["Divide by zero? → raise ValueError"]}))
    ctx.write_artifact("acceptance.json", json.dumps(
        {"rows": [{"ac": "AC-1", "status": "covered"}, {"ac": "AC-2", "status": "missing"}]}))
    ctx.write_artifact("REPORT.md", "# report\n")
    (ctx.art_dir / "browser").mkdir(parents=True, exist_ok=True)
    (ctx.art_dir / "browser" / "step-01.png").write_bytes(b"\x89PNG fake")
    hands = ctx.art_dir.parent / "hands"
    hands.mkdir(parents=True, exist_ok=True)
    (hands / "task-1-0.jsonl").write_text(json.dumps({"type": "step", "text": SECRET}) + "\n")


def test_redact_known_values_and_token_shapes():
    text = (f"a {SECRET} b gho_{'x' * 36} c //h/:_authToken=tok123 "
            "Authorization: Bearer abc.def.ghi https://user:pa55@github.com/x.git")
    out = redact(text, [SECRET])
    assert SECRET not in out and "gho_" not in out and "tok123" not in out
    assert "abc.def.ghi" not in out and "pa55" not in out
    assert "_authToken=" + REDACTED in out and "https://user:" + REDACTED + "@github.com" in out


def test_hand_in_commits_factory_md_and_logs_without_secrets(ctx_factory, monkeypatch):
    monkeypatch.setenv("AUTOMINDS_KEY_TEST", SECRET)
    ctx = ctx_factory(repo="pyrepo")
    _seed(ctx)
    (ctx.workdir / "scratch.txt").write_text("not part of the hand-in")
    sha = hand_in(ctx, "main")
    assert sha and _git(ctx.workdir, "rev-parse", "HEAD").strip() == sha
    changed = _git(ctx.workdir, "show", "--name-only", "--format=", "HEAD").split()
    assert FACTORY_MD in changed
    assert all(p == FACTORY_MD or p.startswith(LOGS_DIR + "/") for p in changed)
    for rel in ("agents/developer.jsonl", "agents/coding-agent/task-1-0.jsonl",
                "tool-commands.jsonl", "events.jsonl", "README.md", "REPORT.md",
                "prompts/developer_brief.md", "artifacts/spec.json", "browser/step-01.png"):
        assert f"{LOGS_DIR}/{rel}" in changed, rel
    files = [ctx.workdir / p for p in changed]
    for f in files:
        text = f.read_bytes().decode("utf-8", errors="replace")
        assert SECRET not in text and "abc123def456ghi789" not in text, f
    assert "ghp_" not in (ctx.workdir / LOGS_DIR / "agents" / "developer.jsonl").read_text()
    md = (ctx.workdir / FACTORY_MD).read_text()
    for heading in ("## How the factory works", "## How it tested its own work",
                    "## Decisions it made, and why", "## Where it got stuck, and what people did",
                    "## Cost and time"):
        assert heading in md
    assert "Divide by zero? → raise ValueError" in md and "chose two tasks" in md
    assert "final push" not in md  # bookkeeping is left out
    assert "Round or floor?" in md and "floor" in md and "Also support modulo" in md
    assert "task 2 blocked" in md and "tests kept failing" in md
    assert "covered by tests: 1 of 2" in md and "qwen3-coder-next" in md
    author = _git(ctx.workdir, "log", "-1", "--format=%an").strip()
    assert author == "AutoMinds Factory"


def test_hand_in_again_replaces_the_logs(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    _seed(ctx)
    assert hand_in(ctx, "main")
    stale = ctx.workdir / LOGS_DIR / "stale.txt"
    stale.write_text("from an older hand-in")
    _git(ctx.workdir, "add", "-f", str(stale))
    _git(ctx.workdir, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "stale")
    hand_in(ctx, "main")
    assert not stale.exists()
    assert "stale.txt" not in _git(ctx.workdir, "ls-files", LOGS_DIR)


def test_factory_md_survives_a_broken_section(ctx_factory):
    ctx = ctx_factory()
    ctx.write_artifact("acceptance.json", "{not json")
    md = build_factory_md(ctx)
    assert md.startswith("# FACTORY.md") and "## Cost and time" in md


def test_contract_check_ignores_the_hand_in_files(ctx_factory):
    ctx = ctx_factory(repo="pyrepo")
    logs = ctx.workdir / LOGS_DIR / "artifacts"
    logs.mkdir(parents=True)
    (logs / "contract.json").write_text('{"value": "make_invoice_total"}')
    (ctx.workdir / FACTORY_MD).write_text("make_invoice_total\n")
    _git(ctx.workdir, "add", "-f", ".")
    _git(ctx.workdir, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "logs")
    items = [ContractItem(id="C-1", kind="symbol", value="make_invoice_total"),
             ContractItem(id="C-2", kind="symbol", value="add")]
    assert check_contract(ctx.workdir, items) == ["C-1"]
