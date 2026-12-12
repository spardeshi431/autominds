import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  getHeartbeat, getHeartbeatPosts, getHeartbeatPreview, getRuns, putHeartbeatSettings, sendHeartbeat,
} from "../api";
import { Badge, type BadgeTone } from "../components/Badge";
import { Tile } from "../components/Tile";
import { clock, dash, prettyJson } from "../format";
import type { HeartbeatKind, HeartbeatPost } from "../types";

const REFRESH_MS = 5000;
const STALLED_S = 180;

const ok = (p: HeartbeatPost) => p.http_status != null && p.http_status >= 200 && p.http_status < 300;

const STATUS_TONE: Record<string, BadgeTone> = {
  working: "info", waiting_on_human: "warn", blocked: "error", done: "ok",
};

function secondsSince(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const t = Date.parse(iso.endsWith("Z") || /[+-]\d\d:\d\d$/.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(t) ? null : Math.max(0, Math.round((Date.now() - t) / 1000));
}

function problems(p: HeartbeatPost): string | null {
  const r = p.response as { problems?: unknown } | null;
  if (r && typeof r === "object" && Array.isArray(r.problems)) return r.problems.join("; ");
  return p.error;
}

export default function Heartbeat() {
  const qc = useQueryClient();
  const view = useQuery({ queryKey: ["heartbeat"], queryFn: getHeartbeat, refetchInterval: REFRESH_MS });
  const posts = useQuery({ queryKey: ["heartbeat-posts"], queryFn: () => getHeartbeatPosts(100), refetchInterval: REFRESH_MS });
  const preview = useQuery({ queryKey: ["heartbeat-preview"], queryFn: () => getHeartbeatPreview(), refetchInterval: REFRESH_MS });
  const runs = useQuery({ queryKey: ["runs"], queryFn: getRuns });

  const [server, setServer] = useState("");
  const [token, setToken] = useState("");
  const [runId, setRunId] = useState("");
  const [intervalS, setIntervalS] = useState(60);
  const [enabled, setEnabled] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [doneMessage, setDoneMessage] = useState("");

  useEffect(() => {
    if (view.data && !loaded) {
      setServer(view.data.server);
      setRunId(view.data.run_id ?? "");
      setIntervalS(view.data.interval_s);
      setEnabled(view.data.enabled);
      setLoaded(true);
    }
  }, [view.data, loaded]);

  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["heartbeat"] });
    void qc.invalidateQueries({ queryKey: ["heartbeat-posts"] });
    void qc.invalidateQueries({ queryKey: ["heartbeat-preview"] });
  };

  const save = useMutation({
    mutationFn: () => putHeartbeatSettings({ enabled, server, token: token || undefined, run_id: runId, interval_s: intervalS }),
    onSuccess: (v) => { setToken(""); setEnabled(v.enabled); refresh(); },
  });
  const send = useMutation({
    mutationFn: ({ kind, message }: { kind: HeartbeatKind; message?: string }) => sendHeartbeat(kind, message),
    onSettled: refresh,
  });

  const v = view.data;
  const p = preview.data?.preview ?? null;
  const list = posts.data ?? [];
  const lastOk = list.find(ok);
  const sinceOk = secondsSince(lastOk?.ts);
  const sent = list.length;
  const failed = list.filter((x) => !ok(x)).length;
  const stages = v?.stages ?? [];
  const stage = p?.stage ?? v?.state?.stage ?? null;
  const position = stage && stages.includes(stage) ? `${stage} ${stages.indexOf(stage) + 1}/${stages.length}` : dash;
  const status = p?.status ?? v?.state?.status ?? null;
  const configured = !!v?.endpoint && !!v?.token;
  const stalled = v?.enabled && configured && status !== "done" && v.following != null &&
    (sinceOk == null || sinceOk > STALLED_S);
  const sendDone = () => {
    if (window.confirm("Send done now? Your finish time is the first done the server receives.")) {
      send.mutate({ kind: "done", message: doneMessage.trim() || undefined });
    }
  };

  return (
    <div className="stack">
      <section className="card" aria-labelledby="hb-h">
        <h1 id="hb-h">Heartbeat</h1>
        <p className="muted">
          Reports this factory to the organizers' Factory Floor screen: the stages at the start, a heartbeat every
          {" "}{v?.interval_s ?? 60} seconds and whenever the stage or status changes, and <code>done</code> at the end.
          It is separate from the run's Floor page and its status posts.
        </p>
        {view.isError ? <p role="alert" className="form-error">{(view.error as Error).message}</p> : null}
        <div className="row">
          <Badge tone={v?.enabled && configured ? "ok" : "neutral"}>{v?.enabled && configured ? "Reporting on" : "Reporting off"}</Badge>
          <Badge tone={v?.reporter_running ? "ok" : "warn"}>{v?.reporter_running ? "Reporter running" : "Reporter not running in this process"}</Badge>
          {v?.endpoint ? <code>POST {v.endpoint}</code> : <span className="muted">No server set</span>}
          {v?.following ? <span>Run <Link to={`/runs/${v.following}`}>{v.following}</Link></span> : <span className="muted">No live run to report</span>}
        </div>
        {stalled ? (
          <p role="alert" className="form-warn">
            No message accepted in the last 3 minutes: the big screen shows this team as STALLED. Check the server and token.
          </p>
        ) : null}
      </section>

      <div className="tiles">
        <Tile label="Stage" value={position} />
        <Tile label="Status" value={status ? <Badge tone={STATUS_TONE[status] ?? "neutral"}>{status}</Badge> : dash} />
        <Tile label="Last accepted message" value={sinceOk == null ? dash : `${sinceOk}s ago`} hint={lastOk ? `${lastOk.type} at ${clock(lastOk.ts)}` : undefined} />
        <Tile label="Messages sent" value={sent} hint={failed ? `${failed} not accepted` : "all accepted"} />
        <Tile label="Finished (done sent)" value={v?.state?.done_at ? clock(v.state.done_at) : dash} />
      </div>

      <section className="card" aria-labelledby="hb-conn">
        <h2 id="hb-conn">Connection</h2>
        <form onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
          <div className="row">
            <label className="grow">Server
              <input className="input" aria-label="Server" placeholder="SERVER, e.g. 10.0.0.5 (port 8787 and /v1/events are added)"
                value={server} onChange={(e) => setServer(e.target.value)} />
            </label>
            <label className="grow">Team token
              <input className="input" type="password" autoComplete="off" aria-label="Team token"
                placeholder={v?.token ? `Token ${v.token} (leave empty to keep)` : "YOUR_TEAM_TOKEN"}
                value={token} onChange={(e) => setToken(e.target.value)} />
            </label>
          </div>
          <div className="row">
            <label className="grow">Run to report
              <select className="input" aria-label="Run to report" value={runId} onChange={(e) => setRunId(e.target.value)}>
                <option value="">Follow the newest live run</option>
                {(runs.data ?? []).map((r) => (
                  <option key={r.id} value={r.id}>{r.id} · {r.status}{r.problem_title ? ` · ${r.problem_title}` : ""}</option>
                ))}
              </select>
            </label>
            <label>Heartbeat every (s)
              <input className="input" type="number" min={10} max={170} aria-label="Heartbeat interval"
                value={intervalS} onChange={(e) => setIntervalS(Number(e.target.value))} />
            </label>
          </div>
          <label className="check">
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
            Report to Factory Floor automatically
          </label>
          {save.isError ? <p role="alert" className="form-error">{(save.error as Error).message}</p> : null}
          <button type="submit" className="btn btn-primary" disabled={save.isPending}>Save</button>
          {save.isSuccess ? <span className="muted"> Saved.</span> : null}
        </form>
      </section>

      <section className="card" aria-labelledby="hb-stages">
        <h2 id="hb-stages">Our stages</h2>
        <div className="row">
          {stages.map((s, i) => (
            <Badge key={s} tone={s === stage ? "info" : "neutral"}>{i + 1}. {s}</Badge>
          ))}
        </div>
      </section>

      <section className="card" aria-labelledby="hb-send">
        <h2 id="hb-send">Send now</h2>
        <p className="muted">Manual sends go to the same server. A stage is only accepted after the stages, so the stages go first when needed.</p>
        <div className="row">
          <button type="button" className="btn btn-secondary btn-sm" disabled={send.isPending || !configured}
            onClick={() => send.mutate({ kind: "ping" })}>Test connection</button>
          <button type="button" className="btn btn-secondary btn-sm" disabled={send.isPending || !configured || !v?.following}
            onClick={() => send.mutate({ kind: "pipeline" })}>Send stages</button>
          <button type="button" className="btn btn-secondary btn-sm" disabled={send.isPending || !configured || !v?.following}
            onClick={() => send.mutate({ kind: "heartbeat" })}>Send heartbeat</button>
        </div>
        <div className="row">
          <input className="input grow" aria-label="Done message" placeholder="Done message (optional, e.g. Feature shipped, 44/44 tests passing)"
            value={doneMessage} onChange={(e) => setDoneMessage(e.target.value)} />
          <button type="button" className="btn btn-danger-outline btn-sm" disabled={send.isPending || !configured || !v?.following}
            onClick={sendDone}>Send done</button>
        </div>
        {send.isError ? <p role="alert" className="form-error">{(send.error as Error).message}</p> : null}
        {send.data ? (
          <p role="status" className={ok(send.data) ? "muted" : "form-error"}>
            {send.data.type}: {send.data.http_status ?? "no answer"}{problems(send.data) ? ` — ${problems(send.data)}` : ""}
          </p>
        ) : null}
      </section>

      <section className="card" aria-labelledby="hb-preview">
        <h2 id="hb-preview">What we send</h2>
        {p ? (
          <>
            <details className="payload"><summary>pipeline</summary><pre>{prettyJson(p.pipeline)}</pre></details>
            <details className="payload" open><summary>heartbeat</summary><pre>{prettyJson(p.heartbeat)}</pre></details>
            <details className="payload"><summary>done</summary><pre>{prettyJson(p.done)}</pre></details>
          </>
        ) : <p className="muted">No run to report yet. Start a run, or pick one above.</p>}
      </section>

      <section className="card" aria-labelledby="hb-log">
        <h2 id="hb-log">Messages</h2>
        {posts.isError ? <p role="alert" className="form-error">{(posts.error as Error).message}</p> : null}
        {list.length === 0 ? <p className="muted">Nothing sent yet.</p> : (
          <div className="table-scroll">
            <table className="data-table">
              <thead><tr><th>Time</th><th>Type</th><th>Why</th><th>Answer</th><th>Message</th></tr></thead>
              <tbody>
                {list.map((x) => (
                  <tr key={x.id ?? x.ts}>
                    <td>{clock(x.ts)}</td>
                    <td>{x.type ?? dash}</td>
                    <td>{x.trigger}</td>
                    <td>
                      <Badge tone={ok(x) ? "ok" : "error"}>{x.http_status ?? "no answer"}</Badge>
                      {!ok(x) && problems(x) ? <span className="form-error"> {problems(x)}</span> : null}
                    </td>
                    <td>
                      <details className="payload"><summary>Sent</summary><pre>{prettyJson(x.payload)}</pre></details>
                      {x.response != null ? <details className="payload"><summary>Reply</summary><pre>{prettyJson(x.response)}</pre></details> : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
