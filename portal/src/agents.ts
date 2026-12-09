// Fixed agent order. Slots 1-8 map to --series-1..8 in this order; later agents share the neutral slot
// (colour is never the only identity signal: every mark is also labelled by name).
export const AGENT_ORDER = ["scout", "standards", "analyst", "planner", "developer", "gate", "reviewer", "qa", "deployer", "reporter", "merge"];
export const SERIES_SLOTS = 8;
export const OTHER_COLOR = "var(--series-other)";

export function agentRank(agent: string): number {
  const i = AGENT_ORDER.indexOf(agent);
  return i === -1 ? AGENT_ORDER.length : i;
}

export function sortAgents<T>(items: T[], key: (t: T) => string): T[] {
  return [...items].sort((a, b) => agentRank(key(a)) - agentRank(key(b)) || key(a).localeCompare(key(b)));
}

export function agentColor(agent: string): string {
  const i = AGENT_ORDER.indexOf(agent);
  return i >= 0 && i < SERIES_SLOTS ? `var(--series-${i + 1})` : OTHER_COLOR;
}

/** Categorical colour by position in an ordered key list (models); beyond the palette -> neutral. */
export function slotColor(index: number): string {
  return index >= 0 && index < SERIES_SLOTS ? `var(--series-${index + 1})` : OTHER_COLOR;
}

/** Agents that fall into the shared neutral "Other" slot (more agents than palette slots). */
export const isOther = (agent: string) => agentColor(agent) === OTHER_COLOR;

/** Single neutral colour for non-agent charts (models, tasks): identity is carried by axis labels. */
export const NEUTRAL_COLOR = "var(--series-neutral)";
