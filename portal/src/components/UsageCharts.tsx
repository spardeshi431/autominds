import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Bar, BarChart, CartesianGrid, Cell, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { getUsage } from "../api";
import { agentColor, NEUTRAL_COLOR, sortAgents } from "../agents";
import { compact, money } from "../format";
import { OtherLegend } from "./OtherLegend";
import type { UsageGroup, UsageRow } from "../types";

const GROUPS: UsageGroup[] = ["agent", "model", "task"];
const label = (group: UsageGroup, key: string) => (group === "task" ? (key === "-" ? "No task" : `Task ${key}`) : key);
const ROW_H = 30;
const axisTick = { fontSize: 12, fill: "var(--coditas-grey-1)" };

function colorFor(group: UsageGroup, key: string): string {
  return group === "agent" ? agentColor(key) : NEUTRAL_COLOR;
}

function UsageTable({ rows, group }: { rows: UsageRow[]; group: UsageGroup }) {
  return (
    <table className="data-table">
      <thead><tr><th>{group}</th><th>Calls</th><th>Tokens in</th><th>Tokens out</th><th>Cost</th></tr></thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.key}><td>{label(group, r.key)}</td><td>{r.calls}</td><td>{compact(r.tokens_in)}</td><td>{compact(r.tokens_out)}</td><td>{money(r.cost_usd)}</td></tr>
        ))}
      </tbody>
    </table>
  );
}

function ChartCard({ title, rows, group, children, legend }: {
  title: string; rows: UsageRow[]; group: UsageGroup; children: ReactNode; legend?: ReactNode;
}) {
  const [table, setTable] = useState(false);
  return (
    <figure className="chart-card">
      <figcaption>
        <h4>{title}</h4>
        <button type="button" className="link-btn" aria-pressed={table} onClick={() => setTable(!table)}>
          {table ? "Show chart" : "Show table"}
        </button>
      </figcaption>
      {rows.length === 0 ? <p className="muted">No LLM calls yet.</p> : table ? <UsageTable rows={orderRows(rows, group)} group={group} /> : (
        <>
          {legend}
          {group === "agent" ? <OtherLegend agents={rows.map((r) => r.key)} /> : null}
          <div className="chart-box" style={{ height: rows.length * ROW_H + 36 }}>
            <ResponsiveContainer width="100%" height="100%">{children as React.ReactElement}</ResponsiveContainer>
          </div>
        </>
      )}
    </figure>
  );
}

export type Datum = { name: string; key: string; color: string; in: number; out: number; cost: number };
/** Chart rows; agent rows follow the fixed agent order (same as the cards). */
export const orderRows = (rows: UsageRow[], group: UsageGroup): UsageRow[] => (group === "agent" ? sortAgents(rows, (r) => r.key) : rows);
export const toData = (rows: UsageRow[], group: UsageGroup): Datum[] =>
  orderRows(rows, group).map((r) => ({ name: label(group, r.key), key: r.key, color: colorFor(group, r.key), in: r.tokens_in, out: r.tokens_out, cost: r.cost_usd }));

function Tip({ active, payload, kind }: { active?: boolean; payload?: { payload: Datum }[]; kind: "tokens" | "cost" }) {
  if (!active || !payload?.length) return null;
  const d = payload[0].payload;
  return (
    <div className="chart-tip">
      <strong>{d.name}</strong>
      {kind === "tokens"
        ? <><div>Input {d.in.toLocaleString()}</div><div>Output {d.out.toLocaleString()}</div></>
        : <div>Cost {money(d.cost)}</div>}
    </div>
  );
}

function Bars({ data, kind, stacked }: { data: Datum[]; kind: "tokens" | "cost"; stacked?: boolean }) {
  const nameWidth = Math.min(160, Math.max(60, Math.max(...data.map((d) => d.name.length)) * 7 + 8));
  return (
    <BarChart data={data} layout="vertical" margin={{ top: 4, right: 24, bottom: 4, left: 0 }} barCategoryGap={8}>
      <CartesianGrid horizontal={false} stroke="var(--grid)" />
      <XAxis type="number" tick={axisTick} stroke="var(--axis)" tickFormatter={(v: number) => (kind === "cost" ? money(v) : compact(v))} />
      <YAxis type="category" dataKey="name" width={nameWidth} tick={axisTick} stroke="var(--axis)" interval={0} />
      <Tooltip cursor={{ fill: "var(--coditas-grey-3)" }} content={<Tip kind={kind} />} />
      {stacked ? (
        <>
          <Bar dataKey="in" stackId="t" name="Input tokens" stroke="var(--surface)" strokeWidth={1} maxBarSize={18}>
            {data.map((d) => <Cell key={d.key} fill={d.color} />)}
          </Bar>
          <Bar dataKey="out" stackId="t" name="Output tokens" stroke="var(--surface)" strokeWidth={1} radius={[0, 4, 4, 0]} maxBarSize={18}>
            {data.map((d) => <Cell key={d.key} fill={d.color} fillOpacity={0.5} />)}
          </Bar>
        </>
      ) : (
        <Bar dataKey="cost" radius={[0, 4, 4, 0]} maxBarSize={18}>
          {data.map((d) => <Cell key={d.key} fill={d.color} />)}
        </Bar>
      )}
    </BarChart>
  );
}

const legend = (
  <p className="chart-legend"><span className="lg-swatch" aria-hidden="true" />Input tokens (solid) <span className="lg-swatch lg-out" aria-hidden="true" />Output tokens (lighter)</p>
);

export function UsageCharts({ runId }: { runId: string }) {
  const [group, setGroup] = useState<UsageGroup>("agent");
  const main = useQuery({ queryKey: ["usage", runId, group], queryFn: () => getUsage(runId, group) });
  const byModel = useQuery({ queryKey: ["usage", runId, "model"], queryFn: () => getUsage(runId, "model") });
  const byTask = useQuery({ queryKey: ["usage", runId, "task"], queryFn: () => getUsage(runId, "task") });
  const mainRows = main.data ?? [];
  const error = main.error ?? byModel.error ?? byTask.error;

  return (
    <div className="stack">
      <div role="radiogroup" aria-label="Group usage by" className="tabs">
        {GROUPS.map((g) => (
          <button key={g} type="button" role="radio" aria-checked={group === g} className="tab" aria-selected={group === g}
            onClick={() => setGroup(g)}>
            {g === "agent" ? "Agent" : g === "model" ? "Model" : "Task"}
          </button>
        ))}
      </div>
      {error ? <p role="alert" className="form-error">{(error as Error).message}</p> : null}
      <div className="charts">
        <ChartCard title={`Tokens by ${group}`} rows={mainRows} group={group}
          legend={legend}>
          <Bars data={toData(mainRows, group)} kind="tokens" stacked />
        </ChartCard>
        <ChartCard title="Cost by model" rows={byModel.data ?? []} group="model">
          <Bars data={toData(byModel.data ?? [], "model")} kind="cost" />
        </ChartCard>
        <ChartCard title="Tokens by task" rows={byTask.data ?? []} group="task" legend={legend}>
          <Bars data={toData(byTask.data ?? [], "task")} kind="tokens" stacked />
        </ChartCard>
      </div>
    </div>
  );
}
