import { isOther } from "../agents";

/** Explains the shared neutral colour: lists whichever agents fell into the "Other" slot. */
export function OtherLegend({ agents }: { agents: string[] }) {
  const other = agents.filter(isOther);
  if (!other.length) return null;
  return (
    <p className="other-legend">
      <span className="tl-key" aria-hidden="true" />Other ({other.join(", ")})
    </p>
  );
}
