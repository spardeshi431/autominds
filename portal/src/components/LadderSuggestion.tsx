import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, http } from "../api";
import type { AutoLadders, ModelSetView } from "../types";

/** GET /api/model-set/suggestion: the ladders automatic selection would use now. */
export interface Suggestion extends AutoLadders {
  /** "probe": scored from probe results; "heuristic": from the model names (no probe yet). */
  source: string;
  /** role -> model -> score 0..1 */
  scores: Record<string, Record<string, number>>;
  /** model -> why it ranks last (quota spent, not served, …) */
  unavailable: Record<string, string>;
  run_id: string | null;
  selection: "manual" | "auto";
  current: Record<string, string[]>;
  differs: boolean;
}

export const getSuggestion = () => http<Suggestion>("/api/model-set/suggestion");
export const applySuggestion = (selection: "manual" | "auto") =>
  http<ModelSetView>("/api/model-set/apply-suggestion", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ selection }),
  });

const message = (e: unknown) => (e instanceof ApiError ? e.detail : (e as Error).message);

interface Props {
  roles: string[];
  onSaved: (message: string) => void;
}

/** The automatic choice per role, why, and an Apply button. Hidden when it cannot be loaded. */
export function LadderSuggestion({ roles, onSaved }: Props) {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["model-set-suggestion"], queryFn: getSuggestion, retry: false });
  const [auto, setAuto] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const s = q.data;
  if (!s) return null;
  const automatic = auto ?? s.selection === "auto";

  const apply = async () => {
    setBusy(true); setError(null);
    try {
      await applySuggestion(automatic ? "auto" : "manual");
      await Promise.all(["model-set", "models", "model-set-suggestion"].map((k) => qc.invalidateQueries({ queryKey: [k] })));
      onSaved(automatic
        ? "Applied — the ladders are now picked automatically at every run start and after every probe"
        : "Applied — the factory is now using the suggested ladders");
    } catch (e) { setError(message(e)); } finally { setBusy(false); }
  };

  return (
    <div className="ladder-suggestion" aria-labelledby="m-suggestion">
      <h3 id="m-suggestion">Suggested ladders</h3>
      <p className="muted">
        {s.source === "probe"
          ? `Scored per role from the probe${s.run_id ? ` (latest batch ${s.run_id})` : ""}: tool calling, code, JSON, review, speed, price, context window and availability.`
          : "No probe results yet: chosen from the model names. Run the probe for a better choice."}
      </p>
      {s.warnings.map((w) => <p key={w} className="form-warn">{w}</p>)}
      <div className="table-scroll">
        <table className="data-table">
          <thead><tr><th>Role</th><th>Suggested</th><th>Why</th></tr></thead>
          <tbody>
            {roles.map((r) => {
              const ladder = s.roles[r] ?? [];
              const same = (s.current[r] ?? []).join() === ladder.join();
              return (
                <tr key={r}>
                  <td>{r}</td>
                  <td>{ladder.join(" → ")}{same ? <span className="muted"> (in use)</span> : null}</td>
                  <td className="muted">{s.reasons[r]}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {error ? <p role="alert" className="form-error">{error}</p> : null}
      <div className="row">
        <label className="check">
          <input type="checkbox" aria-label="Pick automatically at every run start" checked={automatic}
            onChange={(e) => setAuto(e.target.checked)} />
          Pick automatically at every run start
        </label>
        <button type="button" className="btn btn-primary" disabled={busy || (!s.differs && automatic === (s.selection === "auto"))}
          onClick={apply}>Apply suggestion</button>
        {!s.differs ? <span className="muted">The live ladders already match.</span> : null}
      </div>
    </div>
  );
}
