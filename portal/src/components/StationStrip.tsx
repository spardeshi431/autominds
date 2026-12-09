export function StationStrip({ current, stations }: { current: string; stations: string[] }) {
  return (
    <ol className="strip" aria-label="Stations">
      {stations.map((s) => (
        <li key={s} className="strip-chip" aria-current={s === current ? "step" : undefined}>
          {s}
        </li>
      ))}
    </ol>
  );
}
