import { reduceStream, initialStreamState, STREAM_CAP } from "./useRunStream";
import type { Event, RunMetrics } from "./types";

const ev = (id: number): Event => ({ id, ts: "2026-12-09T00:00:00Z", type: "log", actor: null, summary: null, task_id: null, payload: {} });

test("reduceStream appends events in id order and dedupes", () => {
  let s = initialStreamState;
  s = reduceStream(s, { kind: "event", event: ev(2) });
  s = reduceStream(s, { kind: "event", event: ev(1) });
  s = reduceStream(s, { kind: "event", event: ev(2) });
  expect(s.events.map((e) => e.id)).toEqual([1, 2]);
});

test("reduceStream replaces metrics on metrics message", () => {
  const m = (cost: number) => ({ cost_usd: cost }) as RunMetrics;
  let s = reduceStream(initialStreamState, { kind: "metrics", metrics: m(1) });
  s = reduceStream(s, { kind: "metrics", metrics: m(2) });
  expect(s.metrics?.cost_usd).toBe(2);
});

test("reduceStream caps buffer at 2000", () => {
  let s = initialStreamState;
  for (let i = 1; i <= 2005; i++) s = reduceStream(s, { kind: "event", event: ev(i) });
  expect(STREAM_CAP).toBe(2000);
  expect(s.events).toHaveLength(2000);
  expect(s.events[0].id).toBe(6);
  expect(s.events[1999].id).toBe(2005);
});
