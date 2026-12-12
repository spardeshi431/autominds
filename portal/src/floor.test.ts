import { ago, floorHealth } from "./floor";
import type { FloorView } from "./types";

const NOW = Date.parse("2026-12-12T10:00:00Z");
const view = (over: Partial<FloorView> = {}): FloorView => ({
  enabled: true, run_status: "running", url: "http://s:8787/v1/events", token_env: "FACTORY_TOKEN",
  token_set: true, interval_s: 60, stall_s: 180, stages: ["scout", "report"],
  preview: { type: "heartbeat", stage: "scout", status: "working" },
  sent: 3, failed: 0, last_sent_at: "2026-12-12T09:59:30Z", last_ok_at: "2026-12-12T09:59:30Z",
  last_http: 202, last_error: null, finished_at: null, ...over,
});

test("health: off, live, failing, stalled, done", () => {
  expect(floorHealth(view({ enabled: false }), NOW).label).toBe("Factory Floor: off");
  expect(floorHealth(view(), NOW)).toEqual({ tone: "ok", label: "Factory Floor: live · 30s ago", stalled: false });
  expect(floorHealth(view({ last_http: 400 }), NOW).label).toBe("Factory Floor: last send failed (400)");
  const stalled = floorHealth(view({ last_ok_at: "2026-12-12T09:56:00Z" }), NOW);
  expect(stalled.stalled && stalled.tone === "error").toBe(true);
  expect(floorHealth(view({ last_ok_at: null, last_http: 401 }), NOW).label).toBe("Factory Floor: STALLED");
  expect(floorHealth(view({ last_ok_at: "2026-12-12T09:56:00Z", run_status: "failed" }), NOW).stalled).toBe(false);
  expect(floorHealth(view({ finished_at: "2026-12-12T09:50:00Z", preview: { type: "heartbeat", status: "done" } }), NOW).label)
    .toBe("Factory Floor: done ✓");
  expect(floorHealth(view({ sent: 0, last_ok_at: null, last_http: null }), NOW).label).toBe("Factory Floor: not sent yet");
});

test("ago", () => {
  expect(ago(null, NOW)).toBe("never");
  expect(ago("2026-12-12T09:58:55Z", NOW)).toBe("1m 5s ago");
});
