import { agentColor, AGENT_ORDER, isOther, OTHER_COLOR, slotColor, sortAgents } from "./agents";
import { orderRows, toData } from "./components/UsageCharts";

test("agentColor maps the fixed order to series slots and the rest to Other", () => {
  AGENT_ORDER.slice(0, 8).forEach((a, i) => expect(agentColor(a)).toBe(`var(--series-${i + 1})`));
  for (const a of ["deployer", "reporter", "merge", "probe"]) {
    expect(agentColor(a)).toBe(OTHER_COLOR);
    expect(isOther(a)).toBe(true);
  }
  expect(agentColor("qa")).toBe("var(--series-8)");
  expect(isOther("developer")).toBe(false);
});

test("slotColor is stable by index and never cycles", () => {
  expect(slotColor(0)).toBe("var(--series-1)");
  expect(slotColor(7)).toBe("var(--series-8)");
  expect(slotColor(8)).toBe(OTHER_COLOR);
  expect(slotColor(-1)).toBe(OTHER_COLOR);
});

test("sortAgents uses the fixed order with unknown agents last", () => {
  expect(sortAgents(["zeta", "gate", "scout", "alpha"], (a) => a)).toEqual(["scout", "gate", "alpha", "zeta"]);
});

const row = (key: string, i = 1, o = 2) => ({ key, calls: 1, tokens_in: i, tokens_out: o, cost_usd: 0.5 });

test("toData orders agent rows by the fixed order and colours by agent", () => {
  const d = toData([row("reviewer"), row("zeta"), row("scout")], "agent");
  expect(d.map((x) => x.key)).toEqual(["scout", "reviewer", "zeta"]);
  expect(d.map((x) => x.color)).toEqual(["var(--series-1)", "var(--series-7)", OTHER_COLOR]);
  expect(d[0]).toMatchObject({ in: 1, out: 2, cost: 0.5 });
});

test("model and task rows use one neutral colour and keep API order; task keys are labelled", () => {
  const m = toData([row("qwen3-coder"), row("deepseek-v3.2")], "model");
  expect(m.map((x) => x.key)).toEqual(["qwen3-coder", "deepseek-v3.2"]);
  expect(new Set(m.map((x) => x.color)).size).toBe(1);
  expect(m[0].color).not.toBe(agentColor("scout"));
  expect(toData([row("-"), row("3")], "task").map((x) => x.name)).toEqual(["No task", "Task 3"]);
  expect(orderRows([row("b"), row("a")], "model").map((r) => r.key)).toEqual(["b", "a"]);
});
