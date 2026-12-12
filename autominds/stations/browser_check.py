"""Browser check: after a healthy deploy, walk the acceptance criteria in a real browser."""
from __future__ import annotations

import json

from autominds.artifacts import Spec
from autominds.browser import BrowserReport, BrowserTurn, run_browser
from autominds.events import EventType
from autominds.prompts import render
from autominds.stations.base import RunContext

AGENT = "browser"
README_CHARS = 4000
README_NAMES = ("README.md", "README.MD", "readme.md", "README")


def _readme(ctx: RunContext) -> str:
    for name in README_NAMES:
        try:
            return (ctx.workdir / name).read_text(errors="replace")[:README_CHARS]
        except OSError:
            continue
    return ""


def run_browser_check(ctx: RunContext, spec: Spec | None, url: str) -> BrowserReport:
    ctx.agent(AGENT, "working", f"clicking through {url}")
    acs = spec.active_acs() if spec else []
    readme = _readme(ctx)
    schema = json.dumps(BrowserTurn.model_json_schema())

    def decide(state: dict) -> BrowserTurn:
        prompt = render("browser", acs=acs, readme=readme, state=state, schema=schema)
        return ctx.llm.json(agent=AGENT, messages=[{"role": "user", "content": prompt}],
                            schema=BrowserTurn, prompt_name="browser")

    try:
        bc = ctx.cfg.factory.browser_check
        report = run_browser(url, ctx.art_dir / "browser", decide, max_rounds=bc.max_rounds,
                             budget_s=bc.time_budget_s)
    except Exception as exc:  # noqa: BLE001 - run_browser never raises; this is belt and braces
        report = BrowserReport(url=url, error=f"{type(exc).__name__}: {exc}")
    finally:
        ctx.agent(AGENT, "idle")
    ctx.write_artifact("browser.json", report)
    ctx.bus.emit(ctx.run_id, EventType.DECISION, AGENT, report.summary(), url=url, ok=report.ok,
                 steps=len(report.steps), skipped=report.skipped, error=report.error,
                 findings=[f.model_dump() for f in report.findings])
    return report
