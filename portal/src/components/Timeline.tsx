import { useEffect, useState } from "react";
import { agentColor, sortAgents } from "../agents";
import { clock, durationS } from "../format";
import { OtherLegend } from "./OtherLegend";
import type { TimelineItem } from "../types";

const STATUS: Record<string, { color: string; icon: string; label: string }> = {
  done: { color: "var(--status-good)", icon: "✓", label: "done" },
  running: { color: "var(--status-warning)", icon: "●", label: "running" },
  failed: { color: "var(--status-critical)", icon: "✕", label: "failed" },
  blocked: { color: "var(--status-serious)", icon: "!", label: "blocked" },
};
const status = (s: string | null) => STATUS[s ?? ""] ?? { color: "var(--series-other)", icon: "·", label: s ?? "unknown" };
const ms = (iso: string) => new Date(iso).getTime();

export function Timeline({ items }: { items: TimelineItem[] }) {
  const [now, setNow] = useState(() => Date.now());
  const anyRunning = items.some((i) => i.start && !i.end);
  useEffect(() => {
    if (!anyRunning) return;
    const t = setInterval(() => setNow(Date.now()), 5000);
    return () => clearInterval(t);
  }, [anyRunning]);

  const timed = items.filter((i) => i.start);
  if (!timed.length) return <p className="muted">No stations have started yet.</p>;
  const t0 = Math.min(...timed.map((i) => ms(i.start!)));
  const t1 = Math.max(...timed.map((i) => (i.end ? ms(i.end) : now)), t0 + 1000);
  const span = t1 - t0;
  const lanes = sortAgents([...new Set(timed.map((i) => i.agent))], (a) => a);
  const first = timed.find((i) => ms(i.start!) === t0);

  return (
    <div className="timeline">
      <ul className="tl-legend" aria-label="Status legend">
        {Object.values(STATUS).map((s) => (
          <li key={s.label}><span className="tl-swatch" style={{ background: s.color }} aria-hidden="true" />{s.icon} {s.label}</li>
        ))}
      </ul>
      <OtherLegend agents={lanes} />
      {lanes.map((agent) => (
        <div className="tl-lane" key={agent}>
          <span className="tl-label"><span className="tl-key" style={{ background: agentColor(agent) }} aria-hidden="true" />{agent}</span>
          <div className="tl-track">
            {timed.filter((i) => i.agent === agent).map((i, n) => {
              const a = ms(i.start!), b = i.end ? ms(i.end) : now;
              const st = status(i.status);
              const text = `${i.name} · ${i.task_id != null ? `task ${i.task_id}` : "no task"} · ${durationS((b - a) / 1000)} · ${st.icon} ${st.label}`;
              return (
                <button type="button" key={`${i.name}-${i.task_id}-${n}`} className="tl-bar" aria-label={text}
                  style={{ left: `${((a - t0) / span) * 100}%`, width: `${Math.max(((b - a) / span) * 100, 0.6)}%`, background: st.color }}>
                  <span className="tl-tip" role="tooltip">{text}</span>
                </button>
              );
            })}
          </div>
        </div>
      ))}
      <div className="tl-axis"><span>start {clock(first?.start)}</span><span>{durationS(span / 1000)} total</span></div>
    </div>
  );
}
