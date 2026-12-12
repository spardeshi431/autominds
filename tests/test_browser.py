"""Browser check: a real headless Chromium against a tiny local site."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from autominds import orchestrator as orch_mod
from autominds.browser import Action, BrowserTurn, Finding, run_browser, same_origin
from autominds.stations.browser_check import run_browser_check
from autominds.stations.deployer import DeployResult

PAGES = {
    "/": ("text/html", b"""<!doctype html><title>Shop</title>
<h1>Shop</h1><a href="/orders">Orders</a>
<button onclick="document.getElementById('m').hidden=false">Show</button>
<p id="m" hidden>Hello buyer</p>"""),
    "/orders": ("text/html", b"<!doctype html><title>Orders</title><h1>Your orders</h1>"),
    "/broken": ("text/html", b"""<!doctype html><title>Broken</title><h1>Broken</h1>
<script>fetch('/boom'); throw new Error('kaboom');</script>"""),
    "/api": ("application/json", b'{"ok": true}'),
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/boom":
            self.send_response(500)
            self.end_headers()
            return
        kind, body = PAGES.get(self.path, ("text/html", b"<h1>404</h1>"))
        self.send_response(200 if self.path in PAGES else 404)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture(scope="module", autouse=True)
def _chromium():
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Chromium not available: {exc}")


def _script(*turns: BrowserTurn):
    seen: list[dict] = []
    queue = list(turns)

    def decide(state):
        seen.append(state)
        return queue.pop(0)
    return decide, seen


DONE_PASS = BrowserTurn(done=True, findings=[Finding(ac="AC-1", status="pass", note="greeting shown")])


def test_walk_clicks_through_and_screenshots_every_step(site, tmp_path):
    decide, seen = _script(
        BrowserTurn(actions=[Action(action="click", target="role:button:Show"),
                             Action(action="wait_for_text", value="Hello buyer")]),
        BrowserTurn(actions=[Action(action="click", target="role:link:Orders")]),
        DONE_PASS)
    report = run_browser(site, tmp_path / "shots", decide)
    assert report.ok, report
    assert [s.action for s in report.steps] == ["open", "click", "wait_for_text", "click"]
    assert all(s.ok and s.screenshot and Path(s.screenshot).stat().st_size > 0 for s in report.steps)
    assert report.steps[-1].url.endswith("/orders")
    assert 'button "Show"' in seen[0]["snapshot"]  # the model sees the accessibility snapshot
    assert seen[2]["url"].endswith("/orders") and len(seen[2]["history"]) == 4
    assert report.findings[0].status == "pass"
    assert "passed" in report.summary()


def test_page_and_server_errors_fail_the_check(site, tmp_path):
    decide, _ = _script(BrowserTurn(done=True))
    report = run_browser(f"{site}/broken", tmp_path, decide)
    assert not report.ok
    assert any("kaboom" in e for e in report.page_errors)
    assert any(e.startswith("500 GET") and e.endswith("/boom") for e in report.server_errors)


def test_a_failed_finding_fails_the_check(site, tmp_path):
    decide, _ = _script(BrowserTurn(done=True, findings=[
        Finding(ac="AC-1", status="fail", note="no total shown")]))
    report = run_browser(site, tmp_path, decide)
    assert not report.ok and "found problems" in report.summary()


def test_a_missed_element_is_recorded_and_the_walk_goes_on(site, tmp_path):
    decide, seen = _script(
        BrowserTurn(actions=[Action(action="click", target="role:button:Nope"),
                             Action(action="click", target="role:button:Show")]),
        DONE_PASS)
    report = run_browser(site, tmp_path, decide)
    assert [(s.action, s.ok) for s in report.steps] == [("open", True), ("click", False)]
    assert "FAILED" not in report.steps[1].error and report.steps[1].error
    assert seen[1]["history"][1]["ok"] is False  # the next look knows the step failed
    assert report.ok  # a wrong selector is the model's miss, not an app bug


def test_goto_another_site_is_refused(site, tmp_path):
    decide, _ = _script(BrowserTurn(actions=[Action(action="goto", target="https://example.com/")]),
                        BrowserTurn(done=True))
    report = run_browser(site, tmp_path, decide)
    assert not report.steps[1].ok and "own pages" in report.steps[1].error


def test_a_json_api_is_skipped_without_asking_the_model(site, tmp_path):
    decide, seen = _script()
    report = run_browser(f"{site}/api", tmp_path, decide)
    assert report.skipped and "not a web page" in report.skipped and seen == []
    assert "skipped" in report.summary()


def test_a_model_failure_is_recorded_not_raised(site, tmp_path):
    def decide(state):
        raise RuntimeError("model down")
    report = run_browser(site, tmp_path, decide)
    assert "model down" in report.error and report.steps[0].ok


def test_rounds_run_out(site, tmp_path):
    decide, _ = _script(*[BrowserTurn(actions=[Action(action="wait_for_text", value="Shop")])] * 2)
    report = run_browser(site, tmp_path, decide, max_rounds=2)
    assert report.error == "no verdict after 2 rounds"


def test_an_unreachable_app_is_reported(tmp_path):
    decide, seen = _script()
    report = run_browser("http://127.0.0.1:9/", tmp_path, decide)
    assert not report.ok and not report.steps[0].ok and seen == []


def test_same_origin():
    base = "http://127.0.0.1:5173"
    assert same_origin(base, "/orders") == "http://127.0.0.1:5173/orders"
    assert same_origin(base, "orders?x=1") == "http://127.0.0.1:5173/orders?x=1"
    assert same_origin(base, "http://127.0.0.1:5173/a") == "http://127.0.0.1:5173/a"
    assert same_origin(base, "http://127.0.0.1:8000/") is None
    assert same_origin(base, "https://example.com/") is None


def test_station_writes_the_artifact_and_a_decision_event(site, ctx_factory):
    ctx = ctx_factory({"browser": [DONE_PASS]})
    report = run_browser_check(ctx, None, site)
    assert report.ok
    saved = json.loads((ctx.art_dir / "browser.json").read_text())
    assert saved["findings"][0]["ac"] == "AC-1"
    assert (ctx.art_dir / "browser" / "00-open.png").exists()
    ev = ctx.db.one("SELECT * FROM events WHERE actor='browser' AND type='decision'")
    assert "browser check passed" in ev["summary"]
    assert ctx.llm.calls[0]["prompt_name"] == "browser"


def test_a_healthy_deploy_is_clicked_through(orch_env, monkeypatch):
    from tests.test_orchestrator import MUL, _plan, _task
    seen = {}
    monkeypatch.setattr(orch_mod, "run_deploy", lambda ctx, commands: DeployResult(
        method="run_cmd", url="http://127.0.0.1:5173", healthy=True, detail="HTTP 200"))
    monkeypatch.setattr(orch_mod, "run_browser_check",
                        lambda ctx, spec, url: seen.update(url=url, acs=len(spec.active_acs())))
    _rid, status = orch_env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done"
    assert seen["url"] == "http://127.0.0.1:5173" and seen["acs"] >= 1


def test_an_unhealthy_deploy_is_not_clicked_through(orch_env, monkeypatch):
    from tests.test_orchestrator import MUL, _plan, _task
    calls = []
    monkeypatch.setattr(orch_mod, "run_deploy", lambda ctx, commands: DeployResult(
        method="none", url=None, healthy=False, detail="nothing to run"))
    monkeypatch.setattr(orch_mod, "run_browser_check", lambda *a: calls.append(a))
    _rid, status = orch_env.run(_plan(_task(1)), {(1, 0): MUL})
    assert status == "done" and calls == []


def test_the_station_uses_the_configured_round_limit(site, ctx_factory):
    keep_going = BrowserTurn(actions=[Action(action="wait_for_text", value="Shop")])
    ctx = ctx_factory({"browser": [keep_going, keep_going]})
    ctx.cfg.factory.browser_check.max_rounds = 2
    report = run_browser_check(ctx, None, site)
    assert report.error == "no verdict after 2 rounds" and len(ctx.llm.calls) == 2


def test_factory_yaml_sets_the_browser_check_limits():
    from autominds.config import load_config
    bc = load_config(Path(__file__).resolve().parent.parent / "config").factory.browser_check
    assert bc.max_rounds >= 1 and bc.time_budget_s >= 30
