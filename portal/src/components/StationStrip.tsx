export function StationStrip({ current, stations, allDone = false, skipped = [], running = false }: {
  current: string; stations: string[]; allDone?: boolean; skipped?: string[]; running?: boolean;
}) {
  const at = allDone ? stations.length : stations.indexOf(current);
  return (
    <ol className={`strip pipeline${running ? " running" : ""}${allDone ? " all-done" : ""}`} aria-label="Stations">
      {stations.map((s, i) => {
        const skip = skipped.includes(s);
        return (
          <li
            key={s}
            className={`strip-chip${skip ? " skipped" : at >= 0 && i < at ? " done" : ""}`}
            aria-current={!allDone && !skip && s === current ? "step" : undefined}
            aria-label={skip ? `${s} skipped` : undefined}
          >
            {s}{skip ? " (skipped)" : ""}
          </li>
        );
      })}
    </ol>
  );
}
