import { useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getFloor, sendFloor } from "../api";
import { ago, FLOOR_STATUS_LABEL, floorHealth, useNow } from "../floor";
import { clock, compact, dash, money, safeHref } from "../format";
import { Badge } from "../components/Badge";
import { FloorBadge } from "../components/FloorBadge";
import { Loading } from "../components/Loading";
import { StationStrip } from "../components/StationStrip";
import { StatusPosts } from "../components/StatusPosts";
import type { FloorMessage, FloorSendType, FloorSent, FloorView } from "../types";

/** Our tile as the organizers' big screen would show it, built from the next heartbeat. */
function ScreenTile({ view, stalled }: { view: FloorView; stalled: boolean }) {
  const p: FloorMessage = view.preview;
  const status = p.status ?? "working";
  const at = p.stage ? view.stages.indexOf(p.stage) + 1 : 0;
  const pct = p.progress && p.progress.total ? Math.round((100 * p.progress.done) / p.progress.total) : 0;
  const models = p.usage?.by_model ?? [];
  const tokens = models.reduce((n, m) => n + (m.input_tokens ?? 0) + (m.output_tokens ?? 0), 0);
  const cost = models.reduce((n, m) => n + (m.cost_usd ?? 0), 0);
  const deploy = safeHref(p.links?.deploy);
  return (
    <div className={`screen-tile st-${status}${stalled ? " st-stalled" : ""}`} aria-label="Big-screen tile preview">
      <div className="st-top">
        <span className="st-team">AutoMinds</span>
        {deploy ? <a className="st-live" href={deploy} target="_blank" rel="noreferrer">LIVE</a> : null}
        <span className="st-status"><span className="st-dot" aria-hidden="true" />{stalled ? "STALLED" : FLOOR_STATUS_LABEL[status]}</span>
      </div>
      <div className="st-stage">{p.stage ?? dash}{at > 0 ? <span className="st-pos"> {at}/{view.stages.length}</span> : null}</div>
      <div className="st-now">{p.now ?? dash}</div>
      <div className="st-bar" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100} aria-label="Tasks done">
        <div style={{ width: `${pct}%` }} />
      </div>
      <dl className="st-stats">
        <div><dt>Tasks</dt><dd>{p.progress ? `${p.progress.done}/${p.progress.total}` : dash}</dd></div>
        <div><dt>Tests</dt><dd>{p.tests ? <><span className="st-pass">{p.tests.passed} ✓</span> <span className="st-fail">{p.tests.failed} ✗</span></> : dash}</dd></div>
        <div><dt>Agents</dt><dd>{p.agents_active ?? dash}</dd></div>
        <div><dt>Human</dt><dd>{p.human_interventions ?? dash}</dd></div>
        <div><dt>LLM calls</dt><dd>{p.usage?.llm_calls != null ? compact(p.usage.llm_calls) : dash}</dd></div>
        <div><dt>Tokens</dt><dd>{compact(tokens)}{cost > 0 ? ` · ${money(cost)}` : ""}</dd></div>
      </dl>
    </div>
  );
}

function Connection({ view, nowMs }: { view: FloorView; nowMs: number }) {
  return (
    <dl className="kv-list">
      <dt>Reporting</dt><dd>{view.enabled ? <Badge tone="ok">on</Badge> : <Badge tone="neutral">off</Badge>}</dd>
      <dt>Endpoint</dt><dd>{view.url ? <code>{view.url}</code> : <span className="text-warn">not set</span>}</dd>
      <dt>Team token</dt><dd>{view.token_set ? <Badge tone="ok">set ({view.token_env})</Badge> : <span className="text-error">missing: add {view.token_env}=… to .env and restart</span>}</dd>
      <dt>Heartbeat</dt><dd>every {view.interval_s}s · STALLED after {Math.round(view.stall_s / 60)} min of silence</dd>
      <dt>Messages</dt><dd>{view.sent} sent{view.failed ? <>, <span className="text-error">{view.failed} failed</span></> : null}</dd>
      <dt>Last accepted</dt><dd>{view.last_ok_at ? `${clock(view.last_ok_at)} (${ago(view.last_ok_at, nowMs)})` : "never"}</dd>
      <dt>Last reply</dt><dd>{view.last_http != null ? <Badge tone={view.last_http >= 200 && view.last_http < 300 ? "ok" : "error"}>{view.last_http}</Badge> : dash}{view.last_error ? <span className="text-error"> {view.last_error}</span> : null}</dd>
      <dt>Finish time</dt><dd>{view.finished_at ? <Badge tone="ok">done sent at {clock(view.finished_at)}</Badge> : <span className="muted">no done on the screen yet</span>}</dd>
    </dl>
  );
}

function Actions({ runId, view }: { runId: string; view: FloorView }) {
  const qc = useQueryClient();
  const [confirmDone, setConfirmDone] = useState(false);
  const [result, setResult] = useState<{ type: FloorSendType; sent: FloorSent } | null>(null);
  const send = useMutation({
    mutationFn: (type: FloorSendType) => sendFloor(runId, type),
    onSuccess: (sent, type) => {
      setResult({ type, sent });
      setConfirmDone(false);
      void qc.invalidateQueries({ queryKey: ["floor", runId] });
      void qc.invalidateQueries({ queryKey: ["status-posts", runId] });
    },
  });
  const off = !view.enabled || send.isPending;
  const ok = result && result.sent.http_status != null && result.sent.http_status >= 200 && result.sent.http_status < 300;
  return (
    <div className="stack">
      <div className="btn-row">
        <button type="button" className="btn btn-secondary" disabled={off} onClick={() => send.mutate("heartbeat")}>Send heartbeat now</button>
        <button type="button" className="btn btn-secondary" disabled={off} onClick={() => send.mutate("pipeline")}>Send stages again</button>
        {confirmDone ? (
          <>
            <button type="button" className="btn btn-primary" disabled={off} onClick={() => send.mutate("done")}>Confirm: send done</button>
            <button type="button" className="btn btn-secondary" onClick={() => setConfirmDone(false)}>Cancel</button>
          </>
        ) : (
          <button type="button" className="btn btn-danger-outline" disabled={off} onClick={() => setConfirmDone(true)}>Send done…</button>
        )}
      </div>
      {confirmDone ? (
        <p role="status" className="form-warn">
          Done records our finish time on the screen. The factory sends it on its own when the feature is shipped; send it by hand
          only if the run has stopped and you are finishing. A working heartbeat after it clears the finish time.
        </p>
      ) : null}
      {send.isError ? <p role="alert" className="form-error">{(send.error as Error).message}</p> : null}
      {result ? (
        <p role="status" className={ok ? "muted" : "form-error"}>
          {result.type}: {result.sent.http_status != null ? `HTTP ${result.sent.http_status}` : "not delivered"}{result.sent.error ? ` · ${result.sent.error}` : ""}
        </p>
      ) : null}
    </div>
  );
}

export default function Reporting() {
  const { id = "" } = useParams();
  const floor = useQuery({ queryKey: ["floor", id], queryFn: () => getFloor(id), refetchInterval: 5000 });
  const now = useNow(1000);
  const view = floor.data;
  const health = view ? floorHealth(view, now) : null;
  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Reporting</h1>
        <code>{id}</code>
        <FloorBadge runId={id} link={false} />
      </div>
      <p className="muted">
        What AutoMinds tells the organizers' Factory Floor screen: the stages at the start, a heartbeat every minute,
        stage and status changes at once, human interventions, and done when the feature ships.
      </p>
      {floor.isError ? <p role="alert" className="form-error">{(floor.error as Error).message}</p> : null}
      {floor.isLoading ? <Loading text="Loading the reporting state…" /> : null}
      {view && !view.enabled ? (
        <section className="card form-warn" aria-label="Reporting setup">
          <strong>Reporting is off.</strong> In <code>config/status.yaml</code> set <code>enabled: true</code> and{" "}
          <code>url: http://SERVER:8787/v1/events</code>, put <code>{view.token_env}=ft_…</code> in <code>.env</code>, then restart{" "}
          <code>autominds start</code>. The preview below is what would be sent.
        </section>
      ) : null}
      {view ? (
        <>
          <div className="report-cols">
            <section className="card" aria-labelledby="rep-screen">
              <h2 id="rep-screen">On the big screen</h2>
              <ScreenTile view={view} stalled={health?.stalled ?? false} />
            </section>
            <section className="card" aria-labelledby="rep-conn">
              <h2 id="rep-conn">Connection</h2>
              <Connection view={view} nowMs={now} />
              <Actions runId={id} view={view} />
            </section>
          </div>
          <section className="card" aria-labelledby="rep-stages">
            <h2 id="rep-stages">Stages we report</h2>
            <StationStrip current={view.preview.stage ?? ""} stations={view.stages}
              allDone={view.preview.status === "done"} running={view.run_status === "running"} />
          </section>
        </>
      ) : null}
      <section className="card" aria-labelledby="rep-posts">
        <h2 id="rep-posts">Messages sent</h2>
        <StatusPosts runId={id} refetchMs={5000} />
      </section>
    </div>
  );
}
