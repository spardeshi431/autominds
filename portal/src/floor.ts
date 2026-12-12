import { useEffect, useState } from "react";
import type { BadgeTone } from "./components/Badge";
import type { FloorStatus, FloorView } from "./types";

export const FLOOR_STATUS_LABEL: Record<FloorStatus, string> = {
  working: "Working", waiting_on_human: "Waiting on human", blocked: "Blocked", done: "Done",
};

const ok = (code: number | null) => code != null && code >= 200 && code < 300;

/** Seconds between an ISO time and now (ms); null without a time. */
export function ageS(iso: string | null, nowMs: number): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? null : Math.max(0, Math.round((nowMs - t) / 1000));
}

export function ago(iso: string | null, nowMs: number): string {
  const s = ageS(iso, nowMs);
  if (s == null) return "never";
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s ago`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m ago`;
}

export interface FloorHealth { tone: BadgeTone; label: string; stalled: boolean }

/** How our tile on the organizers' screen is doing: off, live, failing, stalled or done. */
export function floorHealth(v: FloorView, nowMs: number): FloorHealth {
  if (!v.enabled) return { tone: "neutral", label: "Factory Floor: off", stalled: false };
  const live = v.run_status === "running";
  const age = ageS(v.last_ok_at, nowMs);
  if (v.finished_at && v.preview.status === "done") {
    return { tone: "ok", label: "Factory Floor: done ✓", stalled: false };
  }
  if (live && (age == null ? v.sent > 0 : age >= v.stall_s)) {
    return { tone: "error", label: "Factory Floor: STALLED", stalled: true };
  }
  if (v.sent === 0) return { tone: "neutral", label: "Factory Floor: not sent yet", stalled: false };
  if (!ok(v.last_http)) {
    return { tone: "warn", label: `Factory Floor: last send failed (${v.last_http ?? "no reply"})`, stalled: false };
  }
  return { tone: "ok", label: `Factory Floor: live · ${ago(v.last_ok_at, nowMs)}`, stalled: false };
}

/** The current time, re-read every `ms`, for "… ago" labels. */
export function useNow(ms = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}
