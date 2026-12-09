import { useEffect, useRef } from "react";
import { useQueryClient, type QueryKey } from "@tanstack/react-query";
import type { Event } from "./types";

export interface InvalidationRule {
  match: (e: Event) => boolean;
  keys: QueryKey[];
}

/**
 * Invalidate query keys when matching stream events arrive. New events are collected and the union of
 * their keys is invalidated once after a trailing debounce, so a burst (or the initial SSE replay of the
 * whole history) becomes one refetch per key.
 */
export function useStreamInvalidation(events: Event[], rules: InvalidationRule[], delayMs = 750): void {
  const client = useQueryClient();
  const lastId = useRef(0);
  const pending = useRef(new Map<string, QueryKey>());
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const rulesRef = useRef(rules);
  rulesRef.current = rules;

  useEffect(() => {
    if (!events.length) { lastId.current = 0; return; }
    const fresh = events.filter((e) => e.id > lastId.current);
    if (!fresh.length) return;
    lastId.current = fresh[fresh.length - 1].id;
    let added = false;
    for (const e of fresh) {
      for (const r of rulesRef.current) {
        if (!r.match(e)) continue;
        for (const k of r.keys) { pending.current.set(JSON.stringify(k), k); added = true; }
      }
    }
    if (!added) return;
    clearTimeout(timer.current);
    timer.current = setTimeout(() => {
      const keys = [...pending.current.values()];
      pending.current.clear();
      for (const queryKey of keys) void client.invalidateQueries({ queryKey });
    }, delayMs);
  }, [events, client, delayMs]);

  useEffect(() => () => clearTimeout(timer.current), []);
}
