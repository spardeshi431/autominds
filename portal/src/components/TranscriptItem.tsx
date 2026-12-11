import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { getTranscriptCall } from "../api";
import { clock, compact, dash, prettyJson } from "../format";
import type { TranscriptItem as Item } from "../types";
import { Loading } from "./Loading";

const ROLES: Record<string, string> = { system: "System", user: "User", assistant: "Assistant", tool: "Tool" };
const roleLabel = (r: string) => ROLES[r] ?? r;
const PREVIEW = 80;
const COLLAPSE_OVER = 600;
const preview = (s: string) => { const t = s.replace(/\s+/g, " ").trim(); return t.length > PREVIEW ? `${t.slice(0, PREVIEW)}…` : t; };

function Meta({ item }: { item: Item }) {
  return (
    <>
      <span className="muted tx-time">{clock(item.ts)}</span>
      {item.truncated ? <span className="badge badge-warn">truncated</span> : null}
    </>
  );
}

function toolCall(tc: unknown, i: number) {
  const fn = (tc as { function?: { name?: string; arguments?: unknown } } | null)?.function;
  const name = fn?.name ?? (tc as { name?: string } | null)?.name ?? "tool call";
  let args: unknown = fn?.arguments ?? (tc as { arguments?: unknown } | null)?.arguments ?? tc;
  if (typeof args === "string") { try { args = JSON.parse(args); } catch { /* show raw string */ } }
  return (
    <div className="tx-tool" key={i}>
      <strong>{name}</strong>
      <pre>{typeof args === "string" ? args : prettyJson(args)}</pre>
    </div>
  );
}

function Prompt({ messages, loading, error }: { messages: Item["messages"]; loading: boolean; error: Error | null }) {
  return (
    <>
      {loading ? <Loading text="Loading prompt…" hints={[]} /> : null}
      {error ? <p role="alert" className="form-error">{error.message}</p> : null}
      {(messages ?? []).map((m, i) => (
        <details key={i} className={`tx-msg tx-role-${m.role}`} open={m.role !== "system" && m.content.length <= COLLAPSE_OVER}>
          <summary><strong>{roleLabel(m.role)}</strong> <span className="muted">{preview(m.content)}</span></summary>
          <div className="tx-text">{m.content}</div>
        </details>
      ))}
    </>
  );
}

export function LlmCallItem({ item, runId }: { item: Item; runId?: string }) {
  const ok = !item.status || item.status === "ok";
  const [opened, setOpened] = useState(false);
  const inline = item.messages ?? null; // a full item already carries its prompt
  const call = useQuery({
    queryKey: ["transcript-call", runId ?? "", item.id],
    queryFn: () => getTranscriptCall(runId ?? "", item.id),
    enabled: opened && inline === null && !!runId,
  });
  const messages = inline ?? call.data?.messages ?? null;
  const count = item.message_count ?? inline?.length ?? 0;
  const reply = call.data?.reply ?? item.reply; // the opened call holds the uncut reply and tool calls
  const toolCalls = call.data?.tool_calls ?? item.tool_calls;
  return (
    <article className="tx-item tx-llm" aria-label="LLM call">
      <header className="tx-head">
        <strong>LLM call</strong>
        <code>{item.model_key ?? dash}</code>
        <span>{`prompt template: ${item.prompt_name ?? "(none)"}`}</span>
        <span className="muted">{`${compact(item.tokens_in ?? 0)} in / ${compact(item.tokens_out ?? 0)} out`}</span>
        <span className="muted">{item.latency_ms != null ? `${item.latency_ms} ms` : dash}</span>
        <span className={`badge ${ok ? "badge-ok" : "badge-error"}`}>{item.status ?? "ok"}</span>
        <Meta item={item} />
      </header>
      <details className="tx-prompt" onToggle={(e) => { if ((e.currentTarget as HTMLDetailsElement).open) setOpened(true); }}>
        <summary>{`Prompt (${count} ${count === 1 ? "message" : "messages"})`}</summary>
        <Prompt messages={messages} loading={call.isLoading} error={call.isError ? (call.error as Error) : null} />
      </details>
      {reply ? <div className="tx-reply"><strong>Reply</strong><div className="tx-text">{reply}</div></div> : null}
      {(toolCalls ?? []).map(toolCall)}
      {!ok ? <p className="form-error"><strong>Error:</strong> {item.error ?? ""}</p> : null}
    </article>
  );
}

export function CommandItem({ item }: { item: Item }) {
  const ok = item.exit_code === 0;
  return (
    <article className="tx-item tx-cmd" aria-label="Command">
      <header className="tx-head">
        <code className="tx-cmdline">{`$ ${item.cmd ?? ""}`}</code>
        <span className="muted">{item.cwd}</span>
        <span className={`badge ${ok ? "badge-ok" : "badge-error"}`}>{`exit ${item.exit_code ?? dash}`}</span>
        <span className="muted">{item.duration_ms != null ? `${item.duration_ms} ms` : dash}</span>
        <Meta item={item} />
      </header>
      {item.output_tail ? <details><summary>Output</summary><pre>{item.output_tail}</pre></details> : null}
    </article>
  );
}

function StepLine({ item }: { item: Item }) {
  if (item.step === "text") return <p className="tx-text">{item.text}</p>;
  if (item.step === "tool_use") {
    return (
      <details className="tx-step-tool">
        <summary><strong>{item.tool}</strong></summary>
        <pre>{prettyJson(item.input)}</pre>
      </details>
    );
  }
  return <p className="muted">{`step finished · ${item.tokens_total ?? 0} tokens`}</p>;
}

/** Consecutive coding-agent steps for one (task, attempt), shown as one block. */
export function AgentStepGroup({ steps }: { steps: Item[] }) {
  const first = steps[0];
  return (
    <section className="tx-item tx-steps" aria-label="Coding agent steps">
      <header className="tx-head">
        <strong>{`Task #${first.task_id ?? dash} · attempt ${first.attempt ?? dash}`}</strong>
        <span className="muted tx-time">{clock(first.ts)}</span>
        {steps.some((s) => s.truncated) ? <span className="badge badge-warn">truncated</span> : null}
      </header>
      {steps.map((s) => <StepLine key={s.id} item={s} />)}
    </section>
  );
}

export function EventItem({ item }: { item: Item }) {
  return (
    <p className="tx-event muted">
      <span className="tx-time">{clock(item.ts)}</span> <code>{item.event_type}</code> {item.summary}
      {item.truncated ? <> <span className="badge badge-warn">truncated</span></> : null}
    </p>
  );
}

type Block = { kind: "steps"; steps: Item[] } | { kind: "item"; item: Item };

function group(items: Item[]): Block[] {
  const blocks: Block[] = [];
  for (const item of items) {
    const last = blocks[blocks.length - 1];
    if (item.kind === "agent_step" && last?.kind === "steps"
      && last.steps[0].task_id === item.task_id && last.steps[0].attempt === item.attempt) last.steps.push(item);
    else blocks.push(item.kind === "agent_step" ? { kind: "steps", steps: [item] } : { kind: "item", item });
  }
  return blocks;
}

export function TranscriptStream({ items, runId }: { items: Item[]; runId?: string }) {
  return (
    <div className="tx-stream">
      {group(items).map((b) => {
        if (b.kind === "steps") return <AgentStepGroup key={b.steps[0].id} steps={b.steps} />;
        const { item } = b;
        if (item.kind === "llm_call") return <LlmCallItem key={item.cursor} item={item} runId={runId} />;
        if (item.kind === "command") return <CommandItem key={item.cursor} item={item} />;
        return <EventItem key={item.cursor} item={item} />;
      })}
    </div>
  );
}
