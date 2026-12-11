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

const p2 = (n: number) => String(n).padStart(2, "0");
/** Parse a backend ISO timestamp; one without an offset is UTC (the backend stores UTC). */
function parseTs(iso: string): Date | null {
  const d = new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso) || !/T\d/.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** HH:MM:SS in the browser's local time zone (used everywhere a timestamp is shown). */
export const clock = (iso: string | null | undefined): string => {
  const d = iso ? parseTs(iso) : null;
  return d ? `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}` : iso || dash;
};

/** YYYY-MM-DD HH:MM in the browser's local time zone. */
export const dateTime = (iso: string | null | undefined): string => {
  const d = iso ? parseTs(iso) : null;
  return d ? `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}:${p2(d.getMinutes())}` : iso || dash;
};

export function prettyJson(v: unknown): string {
  try { return JSON.stringify(v, null, 2) ?? ""; } catch { return String(v); }
}

/** The URL only when it parses and is https; anything else (javascript:, data:, http:) gives null. */
export function safeHref(url: string | null | undefined): string | null {
  if (!url) return null;
  try { return new URL(url).protocol === "https:" ? url : null; } catch { return null; }
}

/** File size for people: 12 B, 4.4 KB, 1.2 MB. */
export function bytes(n: number | null | undefined): string {
  if (n == null) return dash;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}
