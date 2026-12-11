import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { getLlmCall, getLlmCalls } from "../api";
import { clock, dash, money, num, prettyJson } from "../format";
import { Badge } from "./Badge";
import type { LlmCallQuery, LlmCallSummary } from "../types";
import { Loading } from "./Loading";

const uniq = (xs: (string | null)[]) => [...new Set(xs.filter((x): x is string => !!x))].sort();
const isOk = (s: string | null) => s === "ok" || s === "success";

function asText(v: unknown): string {
  return typeof v === "string" ? v : prettyJson(v);
}

/** One line per tool call: `name(arguments)`, arguments pretty-printed when they are JSON. */
function toolCallsText(tcs: unknown): string {
  if (!Array.isArray(tcs)) return "";
  return tcs.map((tc) => {
    const t = tc as { id?: unknown; function?: { name?: unknown; arguments?: unknown }; name?: unknown; arguments?: unknown };
    const fn = t.function ?? t;
    let args = fn.arguments;
    if (typeof args === "string") { try { args = prettyJson(JSON.parse(args)); } catch { /* keep the raw string */ } }
    else if (args !== undefined) args = prettyJson(args);
    return `${String(fn.name ?? "?")}(${args ?? ""})`;
  }).join("\n");
}

interface Msg { role: string; content: string; toolCalls: string }

function requestMessages(req: unknown): Msg[] | null {
  const msgs = (req as { messages?: unknown } | null)?.messages;
  if (!Array.isArray(msgs)) return null;
  return msgs.map((m) => {
    const x = m as { role?: unknown; content?: unknown; tool_calls?: unknown };
    return { role: String(x.role ?? "?"), content: x.content == null ? "" : asText(x.content), toolCalls: toolCallsText(x.tool_calls) };
  });
}

/** Reply content plus its tool calls; handles both the OpenAI shape and the streamed {content, tool_calls} one. */
function responseParts(res: unknown): { text: string; toolCalls: string } {
  const r = res as { choices?: { message?: { content?: unknown; tool_calls?: unknown } }[]; content?: unknown; tool_calls?: unknown } | null;
  const msg = r?.choices?.[0]?.message;
  const c = msg?.content ?? r?.content;
  const toolCalls = toolCallsText(msg?.tool_calls ?? r?.tool_calls);
  if (c === undefined && !toolCalls) return { text: prettyJson(res), toolCalls };
  return { text: c == null ? "" : asText(c), toolCalls };
}

const FOCUSABLE = "button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])";

function CallDrawer({ callId, onClose }: { callId: number; onClose: () => void }) {
  const q = useQuery({ queryKey: ["llm-call", callId], queryFn: () => getLlmCall(callId) });
  const backdrop = useRef<HTMLDivElement>(null);
  const dialog = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLElement | null>(document.activeElement as HTMLElement | null);
  const close = useRef(onClose);
  close.current = onClose;

  useEffect(() => {
    // The page behind is inert while the drawer is open.
    const inerted = [...document.body.children].filter((el) => el !== backdrop.current && !el.hasAttribute("inert"));
    inerted.forEach((el) => el.setAttribute("inert", ""));
    dialog.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") { e.preventDefault(); close.current(); return; }
      if (e.key !== "Tab" || !dialog.current) return;
      const f = [...dialog.current.querySelectorAll<HTMLElement>(FOCUSABLE)];
      if (!f.length) { e.preventDefault(); dialog.current.focus(); return; }
      const first = f[0], last = f[f.length - 1], active = document.activeElement;
      const inside = dialog.current.contains(active);
      if (e.shiftKey && (!inside || active === first || active === dialog.current)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (!inside || active === last)) { e.preventDefault(); first.focus(); }
    };
    document.addEventListener("keydown", onKey);
    const back = opener.current;
    return () => {
      document.removeEventListener("keydown", onKey);
      inerted.forEach((el) => el.removeAttribute("inert"));
      back?.focus?.();
    };
  }, []);
  const d = q.data;
  const msgs = d ? requestMessages(d.request) : null;
  const reply = responseParts(d?.response);
  return (
    <div ref={backdrop} className="drawer-backdrop" onClick={onClose}>
      <div ref={dialog} className="drawer" role="dialog" aria-modal="true" aria-label={`LLM call ${callId}`} tabIndex={-1} onClick={(e) => e.stopPropagation()}>
        <div className="drawer-head">
          <h3>LLM call {callId}</h3>
          <button type="button" className="btn btn-secondary" onClick={onClose}>Close</button>
        </div>
        {q.isError ? <p role="alert" className="form-error">{(q.error as Error).message}</p> : null}
        {q.isLoading ? <Loading text="Loading…" hints={["Gathering every model call…", "Adding up the tokens…"]} /> : null}
        {d ? (
          <div className="drawer-body">
            <p className="muted">{d.agent ?? dash} · {d.model_key ?? dash} · {d.status ?? dash}{d.error ? ` · ${d.error}` : ""}</p>
            <h4>Request</h4>
            {msgs ? msgs.map((m, i) => (
              <div className="msg" key={i}>
                <span className="msg-role">{m.role}</span>
                {m.content || !m.toolCalls ? <pre className="msg-body" tabIndex={0}>{m.content}</pre> : null}
                {m.toolCalls ? <pre className="msg-body" aria-label="Tool calls" tabIndex={0}>{m.toolCalls}</pre> : null}
              </div>
            )) : <pre className="msg-body">{prettyJson(d.request)}</pre>}
            <h4>Response</h4>
            <pre className="msg-body" aria-label="Response text" tabIndex={0}>{reply.text}</pre>
            {reply.toolCalls ? <><h4>Tool calls</h4><pre className="msg-body" aria-label="Response tool calls" tabIndex={0}>{reply.toolCalls}</pre></> : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

export function LlmCallExplorer({ runId }: { runId: string }) {
  const [agent, setAgent] = useState("");
  const [model, setModel] = useState("");
  const [task, setTask] = useState("");
  const [status, setStatus] = useState("");
  const [open, setOpen] = useState<number | null>(null);

  const query: LlmCallQuery = { ...(agent && { agent }), ...(model && { model }), ...(task && { task: Number(task) }) };
  const all = useQuery({ queryKey: ["llm-calls", runId, {}], queryFn: () => getLlmCalls(runId, {}) });
  const filtered = useQuery({ queryKey: ["llm-calls", runId, query], queryFn: () => getLlmCalls(runId, query) });
  const calls: LlmCallSummary[] = (filtered.data ?? []).filter((c) => !status || (status === "ok" ? isOk(c.status) : !isOk(c.status)));
  const base = all.data ?? [];

  const select = (lbl: string, value: string, set: (v: string) => void, options: string[]) => (
    <label className="field">{lbl}
      <select className="input" value={value} onChange={(e) => set(e.target.value)}>
        <option value="">All</option>
        {options.map((o) => <option key={o} value={o}>{o}</option>)}
      </select>
    </label>
  );

  return (
    <div>
      <div className="row filters">
        {select("Agent", agent, setAgent, uniq(base.map((c) => c.agent)))}
        {select("Model", model, setModel, uniq(base.map((c) => c.model_key)))}
        {select("Task", task, setTask, uniq(base.map((c) => (c.task_id == null ? null : String(c.task_id)))))}
        {select("Status", status, setStatus, ["ok", "error"])}
        <span className="muted">{calls.length} calls</span>
      </div>
      {filtered.isError ? <p role="alert" className="form-error">{(filtered.error as Error).message}</p> : null}
      <div className="table-scroll">
        <table className="data-table">
          <thead><tr><th>Time</th><th>Agent</th><th>Task</th><th>Model</th><th>Tokens in / out</th><th>Cost</th><th>Latency</th><th>Status</th></tr></thead>
          <tbody>
            {calls.map((c) => (
              <tr key={c.id} className="click-row">
                <td><button type="button" className="link-btn" aria-label={`Open call ${c.id}`} onClick={() => setOpen(c.id)}>{clock(c.ts_start)}</button></td>
                <td>{c.agent ?? dash}</td>
                <td>{c.task_id ?? dash}</td>
                <td>{c.model_key ?? dash}</td>
                <td>{num(c.prompt_tokens)} / {num(c.completion_tokens)}</td>
                <td>{money(c.cost_usd)}</td>
                <td>{c.latency_ms == null ? dash : `${(c.latency_ms / 1000).toFixed(1)}s`}</td>
                <td><Badge tone={isOk(c.status) ? "ok" : "error"}>{c.status ?? "unknown"}</Badge></td>
              </tr>
            ))}
            {calls.length === 0 ? <tr><td colSpan={8} className="muted">No calls match.</td></tr> : null}
          </tbody>
        </table>
      </div>
      {open !== null ? createPortal(<CallDrawer callId={open} onClose={() => setOpen(null)} />, document.body) : null}
    </div>
  );
}
