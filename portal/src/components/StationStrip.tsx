export function StationStrip({ current, stations, allDone = false }: { current: string; stations: string[]; allDone?: boolean }) {
  const at = allDone ? stations.length : stations.indexOf(current);
  return (
    <ol className="strip" aria-label="Stations">
      {stations.map((s, i) => (
        <li
          key={s}
          className={`strip-chip${at >= 0 && i < at ? " done" : ""}`}
          aria-current={!allDone && s === current ? "step" : undefined}
        >
          {s}
        </li>
      ))}
    </ol>
  );
}
