import { useEffect, useState } from "react";
import { Spinner } from "@coditas-ai/sunset-ui";

const DEFAULT_HINTS = ["Talking to the factory…", "Still on it…", "Big runs take a moment…"];

/** A loading line: Sunset spinner and fixed text, then hints that rotate if the wait runs long. */
export function Loading({ text = "Loading…", hints = DEFAULT_HINTS }: { text?: string; hints?: string[] }) {
  const [tick, setTick] = useState(-1);
  useEffect(() => {
    if (hints.length === 0) return;
    const first = setTimeout(() => setTick(0), 1800);
    const every = setInterval(() => setTick((t) => (t < 0 ? t : t + 1)), 2600);
    return () => { clearTimeout(first); clearInterval(every); };
  }, [hints.length]);
  return (
    <div className="loading" aria-busy="true">
      <span className="loading-spin" aria-hidden="true"><Spinner size="sm" /></span>
      <span className="loading-text">{text}</span>
      {tick >= 0 ? <span key={tick} className="loading-hint">{hints[tick % hints.length]}</span> : null}
    </div>
  );
}
