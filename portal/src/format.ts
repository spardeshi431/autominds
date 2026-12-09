export const dash = "—";

export function compact(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

export function hms(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return `${h}:${String(m).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}

export function mmss(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** Adaptive precision: $0.00 for zero, 2 decimals from one cent, 4 decimals for sub-cent amounts. */
export function money(n: number | null | undefined): string {
  if (n == null) return dash;
  return `$${n > 0 && n < 0.01 ? n.toFixed(4) : n.toFixed(2)}`;
}
export const num = (n: number | null | undefined): string => (n == null ? dash : compact(n));

export function durationS(s: number): string {
  if (s < 1) return "<1s";
  return s >= 3600 ? hms(s) : mmss(s);
}

// Time portion in the ISO string's own offset (no browser timezone conversion).
export const clock = (iso: string | null | undefined): string => (iso ? (/[T ](\d{2}:\d{2}:\d{2})/.exec(iso)?.[1] ?? iso) : dash);

export function prettyJson(v: unknown): string {
  try { return JSON.stringify(v, null, 2) ?? ""; } catch { return String(v); }
}
