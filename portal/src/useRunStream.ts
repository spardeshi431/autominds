import { useEffect, useReducer, useState } from "react";
import type { Event, RunMetrics } from "./types";

export const STREAM_CAP = 2000;
const BACKOFF_START_MS = 1000;
const BACKOFF_MAX_MS = 10000;

export interface StreamState {
  events: Event[];
  metrics: RunMetrics | null;
}
export type StreamMsg =
  | { kind: "event"; event: Event }
  | { kind: "metrics"; metrics: RunMetrics }
  | { kind: "reset" };

export const initialStreamState: StreamState = { events: [], metrics: null };

/** Pure reducer: events sorted by id, deduped by id, newest STREAM_CAP kept. */
export function reduceStream(state: StreamState, msg: StreamMsg): StreamState {
  if (msg.kind === "reset") return initialStreamState;
  if (msg.kind === "metrics") return { ...state, metrics: msg.metrics };
  const { events } = state;
  const last = events.length ? events[events.length - 1].id : -Infinity;
  let next: Event[];
  if (msg.event.id > last) {
    next = [...events, msg.event];
  } else if (events.some((e) => e.id === msg.event.id)) {
    return state;
  } else {
    next = [...events, msg.event].sort((a, b) => a.id - b.id);
  }
  if (next.length > STREAM_CAP) next = next.slice(next.length - STREAM_CAP);
  return { ...state, events: next };
}

export function useRunStream(runId: string): { events: Event[]; metrics: RunMetrics | null; connected: boolean } {
  const [state, dispatch] = useReducer(reduceStream, initialStreamState);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    dispatch({ kind: "reset" });
    let source: EventSource | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let lastId = 0;
    let delay = BACKOFF_START_MS;
    let closed = false;

    const open = () => {
      source = new EventSource(`/api/runs/${encodeURIComponent(runId)}/stream?after=${lastId}`);
      source.onopen = () => {
        delay = BACKOFF_START_MS;
        setConnected(true);
      };
      source.addEventListener("event", (m) => {
        const event = JSON.parse((m as MessageEvent<string>).data) as Event;
        lastId = Math.max(lastId, event.id);
        dispatch({ kind: "event", event });
      });
      source.addEventListener("metrics", (m) => {
        dispatch({ kind: "metrics", metrics: JSON.parse((m as MessageEvent<string>).data) as RunMetrics });
      });
      source.onerror = () => {
        setConnected(false);
        // Close so the browser's own retry does not race ours; reopen with the last seen id.
        source?.close();
        if (closed) return;
        timer = setTimeout(open, delay);
        delay = Math.min(delay * 2, BACKOFF_MAX_MS);
      };
    };
    open();

    return () => {
      closed = true;
      clearTimeout(timer);
      source?.close();
      setConnected(false);
    };
  }, [runId]);

  return { events: state.events, metrics: state.metrics, connected };
}
