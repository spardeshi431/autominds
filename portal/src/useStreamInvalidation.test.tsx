import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { vi } from "vitest";
import { useStreamInvalidation } from "./useStreamInvalidation";
import type { Event } from "./types";

const ev = (id: number, type: string): Event => ({ id, ts: "t", type, actor: null, summary: null, task_id: null, payload: {} });
const rules = [
  { match: (e: Event) => e.type === "llm.call", keys: [["usage", "r1"], ["agents", "r1"]] },
  { match: (e: Event) => e.type === "artifact.written", keys: [["artifact", "r1"]] },
];

function setup() {
  const client = new QueryClient();
  const spy = vi.spyOn(client, "invalidateQueries").mockResolvedValue(undefined);
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const hook = renderHook(({ events }) => useStreamInvalidation(events, rules, 750), { wrapper, initialProps: { events: [] as Event[] } });
  return { spy, ...hook };
}

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); });

test("a burst of 50 matching events invalidates each key exactly once after the delay", () => {
  const { spy, rerender } = setup();
  const burst = Array.from({ length: 50 }, (_, i) => ev(i + 1, "llm.call"));
  rerender({ events: burst });
  act(() => { vi.advanceTimersByTime(749); });
  expect(spy).not.toHaveBeenCalled();
  act(() => { vi.advanceTimersByTime(2); });
  expect(spy).toHaveBeenCalledTimes(2);
  expect(spy.mock.calls.map((c) => c[0]?.queryKey)).toEqual([["usage", "r1"], ["agents", "r1"]]);
});

test("events arriving one at a time within the delay still collapse to one refetch per key", () => {
  const { spy, rerender } = setup();
  const events: Event[] = [];
  for (let i = 1; i <= 10; i++) {
    events.push(ev(i, "llm.call"));
    rerender({ events: [...events] });
    act(() => { vi.advanceTimersByTime(100); });
  }
  expect(spy).not.toHaveBeenCalled();
  act(() => { vi.advanceTimersByTime(800); });
  expect(spy).toHaveBeenCalledTimes(2);
});

test("non-matching events cause no refetch", () => {
  const { spy, rerender } = setup();
  rerender({ events: [ev(1, "log"), ev(2, "hands.step")] });
  act(() => { vi.advanceTimersByTime(5000); });
  expect(spy).not.toHaveBeenCalled();
});

test("already processed events do not trigger again", () => {
  const { spy, rerender } = setup();
  rerender({ events: [ev(1, "artifact.written")] });
  act(() => { vi.advanceTimersByTime(800); });
  expect(spy).toHaveBeenCalledTimes(1);
  rerender({ events: [ev(1, "artifact.written"), ev(2, "log")] });
  act(() => { vi.advanceTimersByTime(800); });
  expect(spy).toHaveBeenCalledTimes(1);
});
