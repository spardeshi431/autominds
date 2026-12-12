import type { RunOptions, StopAfter } from "./types";

export const STOP_ORDER: StopAfter[] = ["spec", "plan", "review", "merge", "full"];
export const STOP_AFTER_LABEL: Record<StopAfter, string> = {
  spec: "Spec only", plan: "Plan", review: "Review \u2014 no merge", merge: "Merge \u2014 no QA or deploy", full: "Everything",
};

type Toggle = "push" | "final_qa" | "deploy";

/** Whether "Run until" leaves this toggle with nothing to do. */
export function excludedByStop(stop: StopAfter, toggle: Toggle): boolean {
  if (stop === "full") return false;
  if (stop === "merge") return toggle !== "push";
  return true;
}

/** Station labels (as drawn on the strip) this run's options leave out. */
export function optionSkipped(o: RunOptions): string[] {
  const out: string[] = [];
  if (o.stop_after === "spec") out.push("Planner");
  if (o.stop_after === "spec" || o.stop_after === "plan") out.push("Develop", "Gate", "Review");
  if (o.stop_after !== "full" && o.stop_after !== "merge") out.push("Merge");
  if (o.stop_after !== "full" || !o.final_qa) out.push("QA");
  if (o.stop_after !== "full" || !o.deploy) out.push("Deploy");
  return out;
}

/** Small header summary of non-default options, or "" when all defaults. */
export function optionsSummary(o: RunOptions): string {
  const parts: string[] = [];
  if (o.stop_after !== "full") parts.push(`Runs until: ${STOP_AFTER_LABEL[o.stop_after]}`);
  if (o.delivery === "push") parts.push("Delivery: push (awaits approval)");
  if (o.delivery === "deploy") parts.push(`Delivery: deploy to ${o.deploy_env ?? "local"} (awaits approval)`);
  if (o.github_review) parts.push("Review on GitHub");
  if (o.stop_after === "full" && !o.final_qa) parts.push("Final QA off");
  if (o.stop_after === "full" && !o.deploy) parts.push("Smoke run off");
  return parts.join(" \u00b7 ");
}
