import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ApiError, autoAssign, saveModelSet } from "../api";
import type { AutoLadders, ModelSetView } from "../types";
import { LadderExplainer } from "./LadderExplainer";
import { LadderSuggestion } from "./LadderSuggestion";

export const MAX_LADDER = 3;

/** A ladder proposal from auto-assign, shown in the editor but not saved. */
export interface Proposal extends AutoLadders {
  /** Keys of the usable models the proposal was made for. */
  modelKeys: string[];
  /** "connect": made from the unsaved Connect models draft; "ladders": from the saved set. */
  origin: "connect" | "ladders";
}

interface Props {
  view: ModelSetView;
  proposal: Proposal | null;
  edits: Record<string, string[]> | null;
  setProposal: (p: Proposal | null) => void;
  setEdits: (e: Record<string, string[]> | null) => void;
  onSaved: (message: string) => void;
}

const message = (e: unknown) => (e instanceof ApiError ? e.detail : (e as Error).message);

export function RoleLadders({ view, proposal, edits, setProposal, setEdits, onSaved }: Props) {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const roles = Object.keys(view.role_descriptions);
  const current = edits ?? proposal?.roles ?? view.roles;
  const reasons = proposal?.reasons ?? view.reasons;
  const warnings = proposal?.warnings ?? view.warnings;
  const usable = proposal?.modelKeys ?? view.models.filter((m) => m.allowed).map((m) => m.key);
  const providers = view.providers.map((p) => ({ name: p.name, base_url: p.base_url }));
  const models = view.models.map((m) => ({
    key: m.key, provider: m.provider, model_id: m.model_id, family: m.family, open_weight: m.open_weight,
    price_in_per_m: m.price_in_per_m, price_out_per_m: m.price_out_per_m,
  }));

  const change = (role: string, ladder: string[]) => { setEdits({ ...current, [role]: ladder }); };
  const move = (role: string, i: number, d: -1 | 1) => {
    const l = [...(current[role] ?? [])];
    [l[i], l[i + d]] = [l[i + d], l[i]];
    change(role, l);
  };

  const run = async (work: () => Promise<void>) => {
    setBusy(true); setError(null);
    try { await work(); } catch (e) { setError(message(e)); } finally { setBusy(false); }
  };
  const preview = () => run(async () => {
    const p = await autoAssign({ providers, models });
    setProposal({ ...p, modelKeys: usable, origin: "ladders" });
    setEdits(null);
  });
  const save = () => run(async () => {
    await saveModelSet({ providers, models, roles: current });
    await Promise.all([
      qc.invalidateQueries({ queryKey: ["model-set"] }),
      qc.invalidateQueries({ queryKey: ["models"] }),
    ]);
    void qc.invalidateQueries({ queryKey: ["model-set-suggestion"] });
    onSaved("Saved — the factory is now using these ladders");
  });
  const fromConfig = view.source === "config";
  const blocked = proposal?.origin === "connect" || fromConfig;

  return (
    <section className="card" aria-labelledby="m-ladders">
      <h2 id="m-ladders">Role ladders</h2>
      <LadderExplainer text={view.explainer} open={view.models.length <= 2} />
      <LadderSuggestion roles={roles} onSaved={onSaved} />
      <h3>Edit by hand</h3>
      {warnings.map((w) => <p key={w} role="alert" className="form-warn">{w}</p>)}
      {proposal ? <p className="form-warn" role="status"><strong>Preview — not saved</strong></p> : null}
      {error ? <p role="alert" className="form-error">{error}</p> : null}
      <div className="ladder-list">
        {roles.map((role) => {
          const ladder = current[role] ?? [];
          const addable = usable.filter((k) => !ladder.includes(k));
          return (
            <div key={role} className="ladder-row">
              <div><strong>{role}</strong> <span className="muted">{view.role_descriptions[role]}</span></div>
              <div className="row">
                {ladder.map((k, i) => (
                  <span key={k} className="strip-chip ladder-chip">
                    {i + 1}. {k}
                    <button type="button" className="chip-btn" aria-label={`Move ${k} up in ${role}`}
                      disabled={i === 0} onClick={() => move(role, i, -1)}>↑</button>
                    <button type="button" className="chip-btn" aria-label={`Move ${k} down in ${role}`}
                      disabled={i === ladder.length - 1} onClick={() => move(role, i, 1)}>↓</button>
                    <button type="button" className="chip-btn" aria-label={`Remove ${k} from ${role}`}
                      disabled={ladder.length <= 1} onClick={() => change(role, ladder.filter((x) => x !== k))}>✕</button>
                  </span>
                ))}
                <select className="input ladder-add" aria-label={`Add model to ${role}`} value=""
                  disabled={ladder.length >= MAX_LADDER || addable.length === 0}
                  onChange={(e) => e.target.value && change(role, [...ladder, e.target.value])}>
                  <option value="">Add model…</option>
                  {addable.map((k) => <option key={k} value={k}>{k}</option>)}
                </select>
              </div>
              {reasons[role] ? <div className="muted">{reasons[role]}</div> : null}
            </div>
          );
        })}
      </div>
      <div className="row">
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={preview}>Auto-assign</button>
        <button type="button" className="btn btn-primary" disabled={busy || blocked} onClick={save}>Save ladders</button>
        {fromConfig
          ? <span className="muted">These ladders come from config/models.yaml: edit that file, or connect models above.</span>
          : blocked ? <span className="muted">Use “Save &amp; use” in Connect models to save this preview.</span> : null}
      </div>
    </section>
  );
}
