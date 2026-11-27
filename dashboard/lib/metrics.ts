import type { Counts, DashboardIndex } from "./schema";

export const gateLabels = {
  Q01: "Schema validity", Q02: "Referential integrity", Q03: "Reference solvability",
  Q04: "Equivalent outputs", Q05: "Negative controls", Q06: "Policy semantics",
  Q07: "Reproducibility", Q08: "Reset independence", Q09: "Trace integrity",
  Q10: "Matched variants", Q11: "Export isolation", Q12: "Duplicate detection",
  Q13: "Reviewer export integrity",
} as const;

export function humanize(value: string) {
  return value.replaceAll("_", " ").replace(/^[a-z]/, (initial) => initial.toUpperCase());
}

export function executed(counts: Counts) {
  return counts.passed + counts.failed + counts.invalid;
}

export function ratio(numerator: number, denominator: number) {
  return denominator === 0 ? "N/A" : `${numerator} / ${denominator}`;
}

export function score(value: number | null) {
  return value === null ? "Not run" : String(value);
}

export function qaLabel(counts: Counts) {
  if (counts.failed) return "failed";
  if (counts.invalid) return "invalid";
  if (counts.not_run || !executed(counts)) return "not_run";
  return "passed";
}

export function readiness(index: DashboardIndex) {
  if (index.qa.counts.failed || index.qa.counts.invalid ||
    index.qa.gates.some((gate) => gate.counts.failed || gate.counts.invalid) ||
    index.samples.some((sample) => sample.qa_counts.failed || sample.qa_counts.invalid)) return "failed";
  if (index.qa.automated_status === "blocked" || index.qa.counts.not_run || !executed(index.qa.counts)) return "not_run";
  return "review_pending";
}

export function summarize(index: DashboardIndex) {
  const references = index.samples.filter((sample) => sample.reference_valid && sample.reference_reward !== null);
  return {
    generated: index.qa.task_count,
    curated: index.samples.length,
    pairs: new Set(index.samples.map((sample) => sample.pair_id)).size,
    families: new Set(index.samples.map((sample) => sample.family)).size,
    qaPassed: index.qa.counts.passed,
    qaExecuted: executed(index.qa.counts),
    references: references.length,
    fullReward: references.filter((sample) => sample.reference_reward === 1).length,
    pendingReviews: index.samples.filter((sample) => sample.review_status === "review_pending").length,
  };
}
