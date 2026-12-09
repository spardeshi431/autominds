import type { ReactNode } from "react";

export type BadgeTone = "neutral" | "ok" | "warn" | "error" | "info";

export function Badge({ tone, children }: { tone: BadgeTone; children: ReactNode }) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}
