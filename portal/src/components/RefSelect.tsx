import { useId } from "react";
import type { RepoRef } from "../types";

const byTask = (a: RepoRef, b: RepoRef) => (a.task_id ?? 0) - (b.task_id ?? 0);

function optionText(r: RepoRef): string {
  const title = r.title ? ` — ${r.title.length > 50 ? `${r.title.slice(0, 49)}…` : r.title}` : "";
  return `${r.label}${title} · ${r.sha.slice(0, 7)}`;
}

export function RefSelect({ label, refs, value, onChange }: {
  label: string; refs: RepoRef[]; value: string; onChange: (name: string) => void;
}) {
  const id = useId();
  const branches = [...refs.filter((r) => r.kind === "target"), ...refs.filter((r) => r.kind === "branch").sort(byTask)];
  const snapshots = [...refs.filter((r) => r.kind === "start"), ...refs.filter((r) => r.kind === "commit").sort(byTask)];
  const known = refs.some((r) => r.name === value);
  const opts = (list: RepoRef[]) => list.map((r) => <option key={r.name} value={r.name}>{optionText(r)}</option>);
  return (
    <div className="field ref-select">
      <label htmlFor={id}>{label}</label>
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)}>
        {value && !known ? <option value={value}>{value.slice(0, 7)}</option> : null}
        <optgroup label="Branches">{opts(branches)}</optgroup>
        <optgroup label="Snapshots">{opts(snapshots)}</optgroup>
      </select>
    </div>
  );
}
