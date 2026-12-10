import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ApiError, autoAssign, discoverModels, saveModelSet } from "../api";
import type { ModelIn, ModelSetDraft, ModelSetView } from "../types";
import { Badge } from "./Badge";
import type { Proposal } from "./RoleLadders";

interface ProviderRow { name: string; base_url: string; api_key: string; key_set: boolean; key_hint: string | null }
interface Found { ids: string[]; error?: string; busy?: boolean }

export function slug(id: string): string {
  return id.toLowerCase().replace(/[^a-z0-9.-]/g, "-").replace(/-+/g, "-").replace(/^-|-$/g, "");
}

const message = (e: unknown) => (e instanceof ApiError ? e.detail : (e as Error).message);

interface Props {
  view: ModelSetView;
  edits: Record<string, string[]> | null;
  setProposal: (p: Proposal | null) => void;
  setEdits: (e: Record<string, string[]> | null) => void;
  onSaved: () => void;
}

export function ConnectModels({ view, edits, setProposal, setEdits, onSaved }: Props) {
  const qc = useQueryClient();
  const portal = view.source === "portal";
  const [rows, setRows] = useState<ProviderRow[]>(() =>
    portal
      ? view.providers.map((p) => ({ name: p.name, base_url: p.base_url, api_key: "", key_set: p.key_set, key_hint: p.key_hint }))
      : [{ name: "", base_url: "", api_key: "", key_set: false, key_hint: null }]);
  const [models, setModels] = useState<ModelIn[]>(() =>
    portal
      ? view.models.map((m) => ({
        key: m.key, provider: m.provider, model_id: m.model_id, family: m.family, open_weight: m.open_weight,
        price_in_per_m: m.price_in_per_m, price_out_per_m: m.price_out_per_m,
      }))
      : []);
  const [found, setFound] = useState<Record<number, Found>>({});
  const [manual, setManual] = useState<Record<number, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  const patchRow = (i: number, p: Partial<ProviderRow>) => setRows((r) => r.map((x, j) => (j === i ? { ...x, ...p } : x)));
  const rename = (i: number, name: string) => {
    const old = rows[i].name;
    patchRow(i, { name });
    setModels((ms) => ms.map((m) => (m.provider === old ? { ...m, provider: name } : m)));
  };
  const has = (provider: string, id: string) => models.some((m) => m.provider === provider && m.model_id === id);
  const uniqueKey = (base: string, taken: ModelIn[]) => {
    let k = base || "model", n = 2;
    while (taken.some((m) => m.key === k)) k = `${base}-${n++}`;
    return k;
  };
  const add = (provider: string, ids: string[]) =>
    setModels((ms) => {
      const out = [...ms];
      for (const id of ids) {
        if (out.some((m) => m.provider === provider && m.model_id === id)) continue;
        out.push({ key: uniqueKey(slug(id), out), provider, model_id: id, family: "", open_weight: true });
      }
      return out;
    });
  const patchModel = (key: string, p: Partial<ModelIn>) => setModels((ms) => ms.map((m) => (m.key === key ? { ...m, ...p } : m)));
  const removeRow = (i: number) => {
    const name = rows[i].name;
    setRows((r) => r.filter((_, j) => j !== i));
    setModels((ms) => ms.filter((m) => m.provider !== name));
    setFound({}); setManual({});
  };

  const discover = async (i: number) => {
    const r = rows[i];
    setFound((f) => ({ ...f, [i]: { ids: f[i]?.ids ?? [], busy: true } }));
    try {
      const out = await discoverModels(r.api_key
        ? { base_url: r.base_url, api_key: r.api_key }
        : { base_url: r.base_url, ...(r.key_set && r.name ? { provider: r.name } : {}) });
      setFound((f) => ({ ...f, [i]: { ids: out.models } }));
      if (out.models.length <= 8) add(r.name, out.models);
    } catch (e) {
      setFound((f) => ({ ...f, [i]: { ids: [], error: message(e) } }));
    }
  };
  const toggle = (provider: string, id: string, on: boolean) =>
    on ? add(provider, [id]) : setModels((ms) => ms.filter((m) => !(m.provider === provider && m.model_id === id)));

  const draft = (withRoles: boolean): ModelSetDraft => ({
    providers: rows.map((r) => ({ name: r.name, base_url: r.base_url, ...(r.api_key ? { api_key: r.api_key } : {}) })),
    models: models.map((m) => ({ ...m, family: m.family || undefined })),
    ...(withRoles && edits ? { roles: edits } : {}),
  });

  const preview = async () => {
    setBusy(true); setError(null); setSaved(false);
    try {
      const p = await autoAssign(draft(false));
      setProposal({ ...p, modelKeys: models.filter((m) => m.open_weight).map((m) => m.key), origin: "connect" });
      setEdits(null);
    } catch (e) { setError(message(e)); } finally { setBusy(false); }
  };
  const save = async () => {
    setBusy(true); setError(null); setSaved(false);
    try {
      const out = await saveModelSet(draft(true));
      setRows((r) => r.map((x) => {
        const pv = out.providers.find((q) => q.name === x.name);
        return { ...x, api_key: "", key_set: pv?.key_set ?? x.key_set, key_hint: pv?.key_hint ?? x.key_hint };
      }));
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["model-set"] }),
        qc.invalidateQueries({ queryKey: ["models"] }),
      ]);
      onSaved();
      setSaved(true);
    } catch (e) { setError(message(e)); } finally { setBusy(false); }
  };

  return (
    <section className="card" aria-labelledby="m-connect">
      <h2 id="m-connect">Connect models</h2>
      {error ? <p role="alert" className="form-error">{error}</p> : null}
      {saved ? <p role="status" className="form-ok">Saved — the factory is now using these models</p> : null}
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
                placeholder={r.key_set ? `key set ${r.key_hint ?? ""}`.trim() : "API key"} value={r.api_key}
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
                      onChange={(e) => toggle(r.name, id, e.target.checked)} />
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
          onClick={() => setRows((r) => [...r, { name: "", base_url: "", api_key: "", key_set: false, key_hint: null }])}>
          Add provider
        </button>
      </div>
      {models.length > 0 ? (
        <div className="table-scroll">
          <table className="data-table">
            <thead><tr><th>Key</th><th>Model</th><th>Family</th><th>Open weight</th><th /></tr></thead>
            <tbody>
              {models.map((m) => (
                <tr key={m.key}>
                  <td><input className="input" aria-label={`Key for ${m.model_id}`} value={m.key}
                    onChange={(e) => patchModel(m.key, { key: e.target.value })} /></td>
                  <td>{m.model_id} <span className="muted">({m.provider})</span></td>
                  <td><input className="input" aria-label={`Family for ${m.model_id}`} placeholder="auto" value={m.family ?? ""}
                    onChange={(e) => patchModel(m.key, { family: e.target.value })} /></td>
                  <td>
                    <label className="check">
                      <input type="checkbox" aria-label={`Open weight ${m.model_id}`} checked={m.open_weight}
                        onChange={(e) => patchModel(m.key, { open_weight: e.target.checked })} />
                      {m.open_weight ? "open weight" : <Badge tone="error">refused in competition mode</Badge>}
                    </label>
                  </td>
                  <td><button type="button" className="btn btn-secondary btn-sm" aria-label={`Remove ${m.model_id}`}
                    onClick={() => setModels((ms) => ms.filter((x) => x.key !== m.key))}>Remove</button></td>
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
