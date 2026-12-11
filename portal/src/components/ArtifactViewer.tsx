import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { getArtifact } from "../api";
import type { Artifact } from "../types";
import { Loading } from "./Loading";

const FIXED = ["spec.md", "plan.md", "context.md", "REPORT.md"];
const rank = (name: string) => FIXED.findIndex((f) => f.toLowerCase() === name.toLowerCase());
export const isViewable = (name: string) => rank(name) >= 0 || /^review_.*\.json$/.test(name);

function pretty(name: string, body: string): string {
  if (!name.endsWith(".json")) return body;
  try { return JSON.stringify(JSON.parse(body), null, 2); } catch { return body; }
}

export function ArtifactViewer({ runId, artifacts }: { runId: string; artifacts: Artifact[] }) {
  const names = artifacts.map((a) => a.name).filter(isViewable).sort(
    (a, b) => (rank(a) + 1 || 99) - (rank(b) + 1 || 99) || a.localeCompare(b));
  const [picked, setPicked] = useState<string | null>(null);
  const selected = picked && names.includes(picked) ? picked : null;
  const body = useQuery({
    queryKey: ["artifact", runId, selected],
    queryFn: () => getArtifact(runId, selected!),
    enabled: selected !== null,
  });
  return (
    <section className="card" aria-label="Artifacts">
      <h3>Artifacts</h3>
      {names.length === 0 ? <p className="muted">No artifacts yet.</p> : (
        <>
          <div role="tablist" className="tabs">
            {names.map((n) => (
              <button key={n} role="tab" type="button" aria-selected={n === selected} className="tab"
                onClick={() => setPicked(n)}>{n}</button>
            ))}
          </div>
          {selected === null ? <p className="muted">Pick an artifact to read it.</p>
            : body.isPending ? <Loading />
            : body.isError ? <p role="alert" className="form-error">{(body.error as Error).message}</p>
            : <pre className="artifact-body">{pretty(selected, body.data)}</pre>}
        </>
      )}
    </section>
  );
}
