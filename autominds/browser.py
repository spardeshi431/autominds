"""Browser check: drive the running app in headless Chromium like a person and screenshot each step.

`run_browser` is plain Playwright with no factory state: `decide` (an LLM in the station) looks at
the page and names the next few actions, until it reports what it saw. Nothing here ever raises:
every failure, the browser's own included, is recorded in the report.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, Field

MAX_ROUNDS = 6
MAX_ACTIONS = 4  # per round: a short plan, then a fresh look at the page
TOTAL_BUDGET_S = 420.0  # the whole walk, LLM calls included
NAV_TIMEOUT_MS = 15_000
ACTION_TIMEOUT_MS = 5_000
SETTLE_TIMEOUT_MS = 3_000
SNAPSHOT_CHARS = 6_000
MAX_ERRORS = 20
INSTALL_HINT = "uv run playwright install --only-shell chromium"


class Action(BaseModel):
    action: Literal["goto", "click", "fill", "press", "select", "wait_for_text"]
    target: str = ""  # role:<role>:<name> | label: | placeholder: | text: | testid: | css: | a path
    value: str = ""


class Finding(BaseModel):
    ac: str
    status: Literal["pass", "fail", "unclear"]
    note: str = ""


class BrowserTurn(BaseModel):
    actions: list[Action] = Field(default_factory=list)
    done: bool = False
    findings: list[Finding] = Field(default_factory=list)


class Step(BaseModel):
    n: int
    action: str
    target: str = ""
    value: str = ""
    ok: bool
    error: str | None = None
    url: str = ""
    screenshot: str | None = None


class BrowserReport(BaseModel):
    url: str
    ok: bool = False  # loaded, no page errors, no 5xx replies, no criterion seen failing
    skipped: str | None = None  # why nothing was checked (not a web page)
    steps: list[Step] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    page_errors: list[str] = Field(default_factory=list)
    server_errors: list[str] = Field(default_factory=list)
    error: str | None = None

    def summary(self) -> str:
        if self.skipped:
            return f"browser check skipped: {self.skipped}"
        if self.error and not self.steps:
            return f"browser check failed: {self.error}"
        bad = [f for f in self.findings if f.status == "fail"]
        seen = len(self.findings) - len(bad)
        parts = [f"{len(self.steps)} steps", f"{seen} of {len(self.findings)} criteria seen working"]
        if self.page_errors:
            parts.append(f"{len(self.page_errors)} page errors")
        if self.server_errors:
            parts.append(f"{len(self.server_errors)} server errors")
        return f"browser check {'passed' if self.ok else 'found problems'}: " + ", ".join(parts)


Decide = Callable[[dict], BrowserTurn]


def locate(page, target: str):
    kind, sep, rest = target.partition(":")
    if not sep:
        return page.get_by_text(target).first
    if kind == "role":
        role, _, name = rest.partition(":")
        return page.get_by_role(role.strip(), name=name.strip() or None).first
    if kind == "label":
        return page.get_by_label(rest).first
    if kind == "placeholder":
        return page.get_by_placeholder(rest).first
    if kind == "text":
        return page.get_by_text(rest).first
    if kind == "testid":
        return page.get_by_test_id(rest).first
    if kind == "css":
        return page.locator(rest).first
    return page.get_by_text(target).first


def same_origin(base: str, target: str) -> str | None:
    """The absolute URL for `target` when it stays on the app's own origin, else None."""
    url = urljoin(base, target or "/")
    b, u = urlparse(base), urlparse(url)
    return url if (u.scheme, u.netloc) == (b.scheme, b.netloc) else None


def _do(page, base: str, a: Action) -> None:
    if a.action == "goto":
        url = same_origin(base, a.target)
        if url is None:
            raise ValueError(f"only the app's own pages may be opened, not {a.target}")
        page.goto(url, timeout=NAV_TIMEOUT_MS)
    elif a.action == "click":
        locate(page, a.target).click(timeout=ACTION_TIMEOUT_MS)
    elif a.action == "fill":
        locate(page, a.target).fill(a.value, timeout=ACTION_TIMEOUT_MS)
    elif a.action == "press":
        if a.target:
            locate(page, a.target).press(a.value or "Enter", timeout=ACTION_TIMEOUT_MS)
        else:
            page.keyboard.press(a.value or "Enter")
    elif a.action == "select":
        locate(page, a.target).select_option(label=a.value, timeout=ACTION_TIMEOUT_MS)
    elif a.action == "wait_for_text":
        page.get_by_text(a.value or a.target).first.wait_for(timeout=ACTION_TIMEOUT_MS)


def _settle(page) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=SETTLE_TIMEOUT_MS)
    except Exception:  # noqa: BLE001, S110 - a page that keeps polling never goes idle; carry on
        pass


def _snapshot(page) -> str:
    try:
        text = page.locator("body").aria_snapshot(timeout=ACTION_TIMEOUT_MS)
    except Exception:  # noqa: BLE001 - fall back to the visible text
        try:
            text = page.inner_text("body", timeout=ACTION_TIMEOUT_MS)
        except Exception:  # noqa: BLE001
            text = ""
    return text[:SNAPSHOT_CHARS]


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:300]


def run_browser(url: str, out_dir: Path, decide: Decide, max_rounds: int = MAX_ROUNDS,
                budget_s: float = TOTAL_BUDGET_S) -> BrowserReport:
    report = BrowserReport(url=url)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        report.error = f"playwright is not installed: {exc}"
        return report
    deadline = time.monotonic() + budget_s
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:  # noqa: BLE001
                report.error = f"Chromium could not start ({_short(exc)}); run `{INSTALL_HINT}`"
                return report
            try:
                _walk(browser, url, out_dir, decide, report, max_rounds, deadline)
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001 - the check must never break the run
        report.error = report.error or _short(exc)
    report.ok = bool(report.steps) and report.steps[0].ok and report.skipped is None and not (
        report.page_errors or report.server_errors
        or any(f.status == "fail" for f in report.findings))
    return report


def _walk(browser, url: str, out_dir: Path, decide: Decide, report: BrowserReport,
          max_rounds: int, deadline: float) -> None:
    page = browser.new_page(viewport={"width": 1280, "height": 800})

    def keep(items: list[str], text: str) -> None:
        if len(items) < MAX_ERRORS:
            items.append(text[:300])

    page.on("console", lambda m: m.type == "error" and keep(report.console_errors, m.text))
    page.on("pageerror", lambda e: keep(report.page_errors, str(e)))
    page.on("response", lambda r: r.status >= 500 and keep(
        report.server_errors, f"{r.status} {r.request.method} {r.url}"))

    def record(action: str, target: str = "", value: str = "", error: str | None = None) -> Step:
        n = len(report.steps)
        shot = out_dir / f"{n:02d}-{action}.png"
        try:
            page.screenshot(path=str(shot), full_page=True)
        except Exception:  # noqa: BLE001
            shot = None
        step = Step(n=n, action=action, target=target, value=value, ok=error is None,
                    error=error, url=page.url, screenshot=str(shot) if shot else None)
        report.steps.append(step)
        return step

    try:
        resp = page.goto(url, timeout=NAV_TIMEOUT_MS)
    except Exception as exc:  # noqa: BLE001
        record("open", url, error=_short(exc))
        return
    kind = (resp.headers.get("content-type", "") if resp else "").lower()
    if resp is not None and "html" not in kind:
        report.skipped = f"{url} is not a web page ({kind or 'no content type'})"
        record("open", url)
        return
    _settle(page)
    record("open", url, error=f"HTTP {resp.status}" if resp and resp.status >= 400 else None)

    for rnd in range(1, max_rounds + 1):
        if time.monotonic() >= deadline:
            report.error = "time budget used up before the walk finished"
            return
        state = {"url": page.url, "title": page.title(), "snapshot": _snapshot(page),
                 "round": rnd, "max_rounds": max_rounds,
                 "history": [s.model_dump() for s in report.steps]}
        try:
            turn = decide(state)
        except Exception as exc:  # noqa: BLE001 - no plan: keep what was seen so far
            report.error = f"no next step: {_short(exc)}"
            return
        for a in turn.actions[:MAX_ACTIONS]:
            try:
                _do(page, url, a)
                _settle(page)
                record(a.action, a.target, a.value)
            except Exception as exc:  # noqa: BLE001 - a missed element is reported, not fatal
                record(a.action, a.target, a.value, error=_short(exc))
                break  # the rest of this plan assumed the step worked: look again
        if turn.done or not turn.actions:
            report.findings = turn.findings
            return
    report.error = f"no verdict after {max_rounds} rounds"
