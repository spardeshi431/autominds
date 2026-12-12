import { useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ApiError, autoAssign, discoverModels, saveModelSet } from "../api";
import type { ModelIn, ModelSetDraft, ModelSetView } from "../types";
import type { Proposal } from "./RoleLadders";
import { Badge } from "./Badge";

interface ProviderRow {
  name: string; base_url: string; api_key: string; key_set: boolean; key_hint: string | null;
  /** Name under which the key is stored; a renamed provider needs its key entered again. */
  stored_as: string;
}
/** Ids that are not chat models: listed by Discover but never ticked for the user. */
export const NON_CHAT = /embed|rerank|whisper|tts|guard|moderation/i;
/** A model in the draft; `rowId` is a stable client-side React key and never sent. */
type DraftModel = ModelIn & { rowId: number };
const blankRow = (): ProviderRow => ({ name: "", base_url: "", api_key: "", key_set: false, key_hint: null, stored_as: "" });
interface Found { ids: string[]; error?: string; busy?: boolean }
/** What the provider's model list says about a model (OpenRouter: context window and prices). */
interface Details { context: number | null; price_in_per_m: number | null; price_out_per_m: number | null }

export function slug(id: string): string {
  return id.toLowerCase().replace(/[^a-z0-9.-]/g, "-").replace(/-+/g, "-").replace(/^-|-$/g, "");
}

const message = (e: unknown) => (e instanceof ApiError ? e.detail : (e as Error).message);

interface Props {
  view: ModelSetView;
  edits: Record<string, string[]> | null;
  /** The unsaved auto-assign preview, if any. */
  proposal: Proposal | null;
  setProposal: (p: Proposal | null) => void;
  setEdits: (e: Record<string, string[]> | null) => void;
  /** Called on every change to the models draft, so a stale preview can be dropped. */
  onModelsChanged: () => void;
  onSaved: (message: string) => void;
}

export function ConnectModels({ view, edits, proposal, setProposal, setEdits, onModelsChanged, onSaved }: Props) {
  const nextId = useRef(1);
  const qc = useQueryClient();
  const portal = view.source === "portal";
  const [rows, setRows] = useState<ProviderRow[]>(() =>
    portal
      ? view.providers.map((p) => ({ name: p.name, base_url: p.base_url, api_key: "", key_set: p.key_set, key_hint: p.key_hint, stored_as: p.name }))
      : [blankRow()]);
  const [models, setModels] = useState<DraftModel[]>(() =>
    portal
      ? view.models.map((m) => ({
        rowId: nextId.current++, key: m.key, provider: m.provider, model_id: m.model_id, family: m.family, open_weight: m.open_weight,
        price_in_per_m: m.price_in_per_m, price_out_per_m: m.price_out_per_m, context: m.context, json_mode: m.json_mode,
      }))
      : []);
  const [found, setFound] = useState<Record<number, Found>>({});
  const [manual, setManual] = useState<Record<number, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [excluded, setExcluded] = useState<Record<number, Set<string>>>({});
  const [busy, setBusy] = useState(false);
  // provider -> model id -> details from Discover: a ref, read by add() in the same tick
  const details = useRef<Record<string, Record<string, Details>>>({});

  const patchRow = (i: number, p: Partial<ProviderRow>) => setRows((r) => r.map((x, j) => (j === i ? { ...x, ...p } : x)));
  const rename = (i: number, name: string) => {
    const old = rows[i].name;
    patchRow(i, { name });
    changeModels((ms) => ms.map((m) => (m.provider === old ? { ...m, provider: name } : m)));
  };
  const changeModels = (fn: (ms: DraftModel[]) => DraftModel[]) => { setModels(fn); onModelsChanged(); };
  const has = (provider: string, id: string) => models.some((m) => m.provider === provider && m.model_id === id);
  const uniqueKey = (base: string, taken: DraftModel[]) => {
    let k = base || "model", n = 2;
    while (taken.some((m) => m.key === k)) k = `${base}-${n++}`;
    return k;
  };
  const add = (provider: string, ids: string[]) =>
    changeModels((ms) => {
      const out = [...ms];
      for (const id of ids) {
        if (out.some((m) => m.provider === provider && m.model_id === id)) continue;
        const d = details.current[provider]?.[id];
        out.push({
          rowId: nextId.current++, key: uniqueKey(slug(id), out), provider, model_id: id, family: "", open_weight: true, json_mode: true,
          // the real context window and prices when the provider states them (never a placeholder)
          ...(d?.context ? { context: d.context } : {}),
          ...(d?.price_in_per_m != null ? { price_in_per_m: d.price_in_per_m } : {}),
          ...(d?.price_out_per_m != null ? { price_out_per_m: d.price_out_per_m } : {}),
        });
      }
      return out;
    });
  const patchModel = (rowId: number, p: Partial<ModelIn>) =>
    changeModels((ms) => ms.map((m) => (m.rowId === rowId ? { ...m, ...p } : m)));
  const removeRow = (i: number) => {
    const name = rows[i].name;
    setRows((r) => r.filter((_, j) => j !== i));
    changeModels((ms) => ms.filter((m) => m.provider !== name));
    setFound({}); setManual({}); setExcluded({});
  };

  const discover = async (i: number) => {
    const r = rows[i];
    setFound((f) => ({ ...f, [i]: { ids: f[i]?.ids ?? [], busy: true } }));
    try {
      const out = await discoverModels(r.api_key
        ? { base_url: r.base_url, api_key: r.api_key }
        : { base_url: r.base_url, ...(storedKey(r) ? { provider: r.name } : {}) }) as { models: string[]; details?: Record<string, Details> };
      details.current[r.name] = out.details ?? {};
      setFound((f) => ({ ...f, [i]: { ids: out.models } }));
      // ids the user unchecked earlier stay out when Discover is run again
      if (out.models.length <= 8) add(r.name, out.models.filter((id) => !excluded[i]?.has(id) && !NON_CHAT.test(id)));
    } catch (e) {
      setFound((f) => ({ ...f, [i]: { ids: [], error: message(e) } }));
    }
  };
  const toggle = (i: number, provider: string, id: string, on: boolean) => {
    setExcluded((x) => {
      const s = new Set(x[i]);
      if (on) s.delete(id); else s.add(id);
      return { ...x, [i]: s };
    });
    if (on) add(provider, [id]);
    else changeModels((ms) => ms.filter((m) => !(m.provider === provider && m.model_id === id)));
  };

  const storedKey = (r: ProviderRow) => r.key_set && r.name === r.stored_as;
  // the same models as the saved set, nothing previewed or edited: keep its ladders as they are
  const sameModels = portal && models.length === view.models.length
    && models.every((m, i) => m.key === view.models[i].key && m.open_weight === view.models[i].open_weight);
  const draft = (withRoles: boolean): ModelSetDraft => ({
    providers: rows.map((r) => ({ name: r.name, base_url: r.base_url, ...(r.api_key ? { api_key: r.api_key } : {}) })),
    models: models.map(({ rowId: _id, ...m }) => ({ ...m, family: m.family || undefined })),
    ...(withRoles && edits ? { roles: edits } : withRoles && sameModels && !proposal ? { roles: view.roles } : {}),
  });

  const preview = async () => {
    setBusy(true); setError(null);
    try {
      const p = await autoAssign(draft(false));
      setProposal({ ...p, modelKeys: models.filter((m) => m.open_weight).map((m) => m.key), origin: "connect" });
      setEdits(null);
    } catch (e) { setError(message(e)); } finally { setBusy(false); }
  };
  const save = async () => {
    setBusy(true); setError(null);
    try {
      const out = await saveModelSet(draft(true));
      setRows((r) => r.map((x) => {
        const pv = out.providers.find((q) => q.name === x.name);
        return {
          ...x, api_key: "", key_set: pv?.key_set ?? x.key_set, key_hint: pv?.key_hint ?? x.key_hint, stored_as: x.name,
        };
      }));
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["model-set"] }),
        qc.invalidateQueries({ queryKey: ["models"] }),
      ]);
      onSaved("Saved — the factory is now using these models");
    } catch (e) { setError(message(e)); } finally { setBusy(false); }
  };

  return (
    <section className="card" aria-labelledby="m-connect">
      <h2 id="m-connect">Connect models</h2>
      {error ? <p role="alert" className="form-error">{error}</p> : null}
      {rows.map((r, i) => {
        const f = found[i];
        return (
          <fieldset key={i} className="provider-row">
            <legend className="muted">Provider {i + 1}</legend>
            <div className="row">
              <input className="input grow" aria-label="Provider name" placeholder="Provider name" value={r.name}
                onChange={(e) => rename(i, e.target.value)} />
              <input className="input grow" aria-label="Base URL" placeholder="https://host/v1" value={r.base_url}
                onChange={(e) => patchRow(i, { base_url: e.target.value })} />
              <input className="input grow" type="password" autoComplete="off" aria-label="API key"
                placeholder={storedKey(r) ? `key set ${r.key_hint ?? ""}`.trim()
                  : r.key_set ? "enter the key for the renamed provider" : "API key"} value={r.api_key}
                onChange={(e) => patchRow(i, { api_key: e.target.value })} />
              <button type="button" className="btn btn-secondary btn-sm" disabled={f?.busy} onClick={() => discover(i)}>
                {f?.busy ? "Discovering…" : "Discover models"}
              </button>
              {rows.length > 1 ? (
                <button type="button" className="btn btn-secondary btn-sm" aria-label={`Remove provider ${r.name || i + 1}`}
                  onClick={() => removeRow(i)}>Remove</button>
              ) : null}
            </div>
            {f?.error ? <p role="alert" className="form-error">{f.error}</p> : null}
            {f && f.ids.length > 0 ? (
              <div className="row">
                {f.ids.map((id) => (
                  <label key={id} className="check">
                    <input type="checkbox" aria-label={`Include ${id}`} checked={has(r.name, id)}
                      onChange={(e) => toggle(i, r.name, id, e.target.checked)} />
                    {id}
                  </label>
                ))}
              </div>
            ) : null}
            <div className="row">
              <input className="input grow" aria-label={`Add model id to ${r.name || `provider ${i + 1}`}`} placeholder="Add model id"
                value={manual[i] ?? ""} onChange={(e) => setManual((m) => ({ ...m, [i]: e.target.value }))} />
              <button type="button" className="btn btn-secondary btn-sm" disabled={!(manual[i] ?? "").trim()}
                onClick={() => { add(r.name, [manual[i].trim()]); setManual((m) => ({ ...m, [i]: "" })); }}>Add</button>
            </div>
          </fieldset>
        );
      })}
      <div className="row">
        <button type="button" className="btn btn-secondary btn-sm"
          onClick={() => setRows((r) => [...r, blankRow()])}>
          Add provider
        </button>
      </div>
      {models.length > 0 ? (
        <div className="table-scroll">
          <table className="data-table">
            <thead><tr><th>Key</th><th>Model</th><th>Family</th><th>Context</th><th>Open weight</th><th>JSON mode</th><th /></tr></thead>
            <tbody>
              {models.map((m) => (
                <tr key={m.rowId}>
                  <td><input className="input" aria-label={`Key for ${m.model_id}`} value={m.key}
                    onChange={(e) => patchModel(m.rowId, { key: e.target.value })} /></td>
                  <td>{m.model_id} <span className="muted">({m.provider})</span></td>
                  <td><input className="input" aria-label={`Family for ${m.model_id}`} placeholder="auto" value={m.family ?? ""}
                    onChange={(e) => patchModel(m.rowId, { family: e.target.value })} /></td>
                  <td><input className="input" type="number" min={1024} step={1024} aria-label={`Context for ${m.model_id}`}
                    placeholder="from provider" value={m.context ?? ""}
                    onChange={(e) => patchModel(m.rowId, { context: e.target.value ? Number(e.target.value) : undefined })} /></td>
                  <td>
                    <label className="check">
                      <input type="checkbox" aria-label={`Open weight ${m.model_id}`} checked={m.open_weight}
                        onChange={(e) => patchModel(m.rowId, { open_weight: e.target.checked })} />
                      {m.open_weight ? "open weight" : <Badge tone="error">refused in competition mode</Badge>}
                    </label>
                  </td>
                  <td>
                    <label className="check">
                      <input type="checkbox" aria-label={`JSON mode ${m.model_id}`} checked={m.json_mode ?? true}
                        onChange={(e) => patchModel(m.rowId, { json_mode: e.target.checked })} />
                      JSON mode
                    </label>
                  </td>
                  <td><button type="button" className="btn btn-secondary btn-sm" aria-label={`Remove ${m.model_id}`}
                    onClick={() => changeModels((ms) => ms.filter((x) => x.rowId !== m.rowId))}>Remove</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <p className="muted">No models yet — discover them from a provider or add an id.</p>}
      <div className="row">
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={preview}>Preview ladders</button>
        <button type="button" className="btn btn-primary" disabled={busy} onClick={save}>Save &amp; use</button>
      </div>
    </section>
  );
}
