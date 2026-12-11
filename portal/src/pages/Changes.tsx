import { useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ApiError, getArtifact, getRepoCompare, getRepoRefs, getReviewThreads, getStages } from "../api";
import { useRunStream } from "../useRunStream";
import { useStreamInvalidation } from "../useStreamInvalidation";
import { RefSelect } from "../components/RefSelect";
import { DiffView, noHunkNote } from "../components/DiffView";
import { safeHref } from "../format";
import { errorText } from "./Repo";
import type { ChangedFile, Event, ReviewThread } from "../types";
import { Loading } from "../components/Loading";

const REVIEW_EVENTS = /^(review\.verdict|task\.status|decision)$/;
const THREAD_STATUS: Record<string, string> = { open: "open", resolved: "resolved", wont_fix: "won't fix" };
const REPLY_STATUS: Record<string, string> = { fixed: "fixed", wont_fix: "won't fix", not_addressed: "not yet" };
const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

function ReviewList({ runId, taskId, events }: { runId: string; taskId: number; events: Event[] }) {
  useStreamInvalidation(events, [
    { match: (e) => REVIEW_EVENTS.test(e.type) && e.task_id === taskId, keys: [["review-threads", runId, taskId]] },
  ]);
  const q = useQuery({ queryKey: ["review-threads", runId, taskId], queryFn: () => getReviewThreads(runId, taskId) });
  const threads: ReviewThread[] = q.data ?? [];
  if (q.error) return <p role="alert" className="form-error">{errorText(q.error)}</p>;
  if (q.data && threads.length === 0) return <p className="muted">No review comments yet.</p>;
  if (threads.length === 0) return null;
  return (
    <ul className="review-list" aria-label="Review">
      {threads.map((th) => (
        <li key={th.id} className="review-thread">
          <div className="review-head">
            <span className={`review-status review-${th.status}`}>{THREAD_STATUS[th.status] ?? th.status}</span>{" "}
            <span className={`sev sev-${th.severity}`}>{th.severity}</span>
            {th.file ? <>{" "}<code>{th.line != null ? `${th.file}:${th.line}` : th.file}</code></> : null}
            {safeHref(th.gh_url) ? <>{" "}<a href={safeHref(th.gh_url)!} target="_blank" rel="noopener noreferrer">View on GitHub</a></> : null}
          </div>
          <p className="review-text">{th.text}</p>
          <ul className="review-replies">
            {th.replies.map((r) => (
              <li key={r.id}>
                {`${cap(r.author)} · round ${r.round}: ${r.text}`}
                {r.status ? <span className="muted">{` (${REPLY_STATUS[r.status] ?? r.status})`}</span> : null}
              </li>
            ))}
          </ul>
        </li>
      ))}
    </ul>
  );
}

const CHANGE_EVENTS = /^(task\.status|git\.merge|station\.enter|station\.exit|artifact\.written)$/;
const STATUS_WORDS: Record<string, string> = { A: "added", M: "modified", D: "deleted", R: "renamed", C: "copied", T: "type changed" };
const statusWord = (s: string) => STATUS_WORDS[s.charAt(0)] ?? "changed";
const fsClass = (s: string) => `file-status fs-${statusWord(s).split(" ")[0]}`;
// "+3 −1" (or "binary") with a five-box bar like GitHub's; the bar has no text
function Counts({ f }: { f: ChangedFile }) {
  if (f.additions == null || f.deletions == null) return <span className="diffstat muted">binary</span>;
  const total = f.additions + f.deletions;
  const green = total === 0 ? 0 : Math.round((f.additions / total) * 5);
  const red = total === 0 ? 0 : Math.min(5 - green, Math.round((f.deletions / total) * 5));
  return (
    <span className="diffstat">
      <span className="ds-add">+{f.additions}</span> <span className="ds-del">−{f.deletions}</span>
      <span className="ds-bar" aria-hidden="true">{[0, 1, 2, 3, 4].map((i) => <i key={i} className={i < green ? "a" : i < green + red ? "d" : ""} />)}</span>
    </span>
  );
}

function pretty(text: string): string {
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

export default function Changes() {
  const { id = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const stream = useRunStream(id);
  const [artifact, setArtifact] = useState<string | null>(null);

  const refsQ = useQuery({
    queryKey: ["repo-refs", id],
    queryFn: async () => {
      try { return await getRepoRefs(id); } catch (e) {
        if (e instanceof ApiError && e.status === 404) return [];
        throw e;
      }
    },
  });
  const stages = useQuery({ queryKey: ["stages", id], queryFn: () => getStages(id) });
  const art = useQuery({ queryKey: ["artifact", id, artifact], enabled: artifact !== null, queryFn: () => getArtifact(id, artifact!) });

  const refs = refsQ.data ?? [];
  const start = refs.find((r) => r.kind === "start");
  const target = refs.find((r) => r.kind === "target");
  // review mode: the stack top is the highest reviewed task; a blocked task's branch holds parked work
  const branches = refs.filter((r) => r.kind === "branch").sort((a, b) => (b.task_id ?? 0) - (a.task_id ?? 0));
  const top = branches.find((r) => r.status === "reviewed") ?? branches[0];
  const defBase = (start ?? refs[0])?.name ?? "";
  const defHead = (target && start && target.sha !== start.sha ? target : (top ?? target))?.name ?? "";
  const base = params.get("base") ?? defBase;
  const head = params.get("head") ?? defHead;
  const path = params.get("path") ?? "";
  const ready = base !== "" && head !== "" && base !== head;

  const files = useQuery({ queryKey: ["repo-compare", id, base, head], enabled: ready, queryFn: () => getRepoCompare(id, base, head, undefined) });
  const binary = path !== "" && (files.data?.files ?? []).some((f) => f.path === path && (f.additions == null || f.deletions == null));
  const diff = useQuery({ queryKey: ["repo-compare", id, base, head, path], enabled: ready && path !== "" && files.isSuccess && !binary, queryFn: () => getRepoCompare(id, base, head, path) });

  useStreamInvalidation(stream.events, [
    { match: (e) => CHANGE_EVENTS.test(e.type), keys: [["repo-refs", id], ["stages", id], ["repo-compare", id], ["artifact", id]] },
    // events with no task refresh every review list; task events are handled by each list itself
    { match: (e) => REVIEW_EVENTS.test(e.type) && e.task_id == null, keys: [["review-threads", id]] },
  ]);

  const select = (next: Record<string, string | null>) => {
    const p = new URLSearchParams(params);
    for (const [k, v] of Object.entries(next)) { if (v) p.set(k, v); else p.delete(k); }
    setParams(p);
  };
  const error = stages.error ?? refsQ.error ?? files.error ?? diff.error;
  const data = stages.data;

  return (
    <div className="floor">
      <div className="floor-head">
        <h1>Changes</h1>
        <code>{id}</code>
        <span className={`conn${stream.connected ? " is-live" : ""}`}>{stream.connected ? "live" : "reconnecting…"}</span>
      </div>
      {error ? <p role="alert" className="form-error">{errorText(error)}</p> : null}

      <section className="card" aria-label="Stages">
        <h2>Stages</h2>
        {data && data.stations.length === 0 ? <p className="muted">No stages yet.</p> : null}
        <ol className="stage-list" aria-label="Stations">
          {(data?.stations ?? []).map((s, i) => (
            <li key={`${s.name}-${s.task_id ?? ""}-${i}`}>
              <strong>{s.name}</strong>
              {s.task_id != null ? <span className="muted"> #{s.task_id}</span> : null}
              {" "}<span className={`stage-status st-${s.status ?? "pending"}${s.status === "skipped" ? " muted" : ""}`}>{s.status ?? "pending"}</span>
              {s.artifacts.map((a) => (
                <button key={a} type="button" className="btn btn-sm btn-secondary" onClick={() => setArtifact(a)}>{a}</button>
              ))}
            </li>
          ))}
        </ol>
        {artifact !== null ? (
          <div className="artifact-panel">
            <div className="fv-head"><code>{artifact}</code><button type="button" className="btn btn-sm btn-secondary" onClick={() => setArtifact(null)}>Close</button></div>
            {art.isLoading ? <Loading /> : null}
            {art.data !== undefined ? <pre data-testid="artifact-text" className="artifact-text">{pretty(art.data)}</pre> : null}
          </div>
        ) : null}
        <div className="task-cards">
          {(data?.tasks ?? []).map((t) => {
            const linked = !!(t.base_sha && t.head_sha);
            return (
              <article key={t.id} className="task-card">
                <h3>{`#${t.id} ${t.title ?? ""}`.trim()}<span className="muted">{` · ${t.status ?? "pending"}${t.branch ? ` · ${t.branch}` : ""}`}</span></h3>
                <ul className="file-list">
                  {t.files.map((f) => (
                    <li key={f.path}>
                      {linked ? (
                        <button type="button" className="file-link" onClick={() => select({ base: t.base_sha!, head: t.head_sha!, path: f.path })}>
                          <span className={fsClass(f.status)}>{statusWord(f.status)}</span> {f.path} <Counts f={f} />
                        </button>
                      ) : (
                        <span><span className={fsClass(f.status)}>{statusWord(f.status)}</span> {f.path} <Counts f={f} /></span>
                      )}
                    </li>
                  ))}
                </ul>
                {t.files_truncated ? <p className="muted">more files not shown</p> : null}
                <h4>Review</h4>
                <ReviewList runId={id} taskId={t.id} events={stream.events} />
              </article>
            );
          })}
        </div>
      </section>

      <section className="card" aria-label="Compare">
        <h2>Compare</h2>
        {refs.length === 0 && !refsQ.isLoading ? <p className="muted">This run has no repository to show yet.</p> : (
          <>
            <div className="compare-pickers">
              <RefSelect label="From" refs={refs} value={base} onChange={(r) => select({ base: r, head, path: null })} />
              <RefSelect label="To" refs={refs} value={head} onChange={(r) => select({ base, head: r, path: null })} />
            </div>
            {!ready && base !== "" && head !== "" ? <p className="muted">Pick two different points to compare.</p> : null}
            {files.isLoading ? <Loading text="Comparing…" hints={["Walking both commits…", "Lining up the changed files…"]} /> : null}
            {files.data ? (
              <>
                {files.data.files.length === 0 ? <p className="muted">No changed files.</p> : null}
                <ul className="file-list" aria-label="Changed files">
                  {files.data.files.map((f) => (
                    <li key={f.path}>
                      <span className={fsClass(f.status)}>{statusWord(f.status)}</span>{" "}
                      <button type="button" className="file-link" aria-current={f.path === path ? "true" : undefined} onClick={() => select({ path: f.path })}>{f.path}</button>{" "}
                      <Counts f={f} />
                      {f.status.charAt(0) !== "D" ? (
                        <>{" "}<Link to={`/runs/${encodeURIComponent(id)}/repo?${new URLSearchParams({ ref: head, path: f.path })}`}>View file</Link></>
                      ) : null}
                    </li>
                  ))}
                </ul>
                {files.data.truncated ? <p className="muted">Showing the first 5 000 changed files.</p> : null}
              </>
            ) : null}
            {binary ? <p className="muted">Binary file — no text diff.</p> : null}
            {path && !binary && diff.isLoading ? <Loading text="Loading diff…" hints={["Computing the diff…"]} /> : null}
            {!binary && diff.data?.diff != null ? (
              /^@@ /m.test(diff.data.diff)
                ? <DiffView diff={diff.data.diff} truncated={diff.data.diff_truncated} />
                : <p className="muted">{noHunkNote(diff.data.diff)}</p>
            ) : null}
          </>
        )}
      </section>
    </div>
  );
}
