export function StationStrip({ current, stations }: { current: string; stations: string[] }) {
  const at = stations.indexOf(current);
  return (
    <ol className="strip" aria-label="Stations">
      {stations.map((s, i) => (
        <li
          key={s}
          className={`strip-chip${at >= 0 && i < at ? " done" : ""}`}
          aria-current={s === current ? "step" : undefined}
        >
          {s}
        </li>
      ))}
    </ol>
  );
}
