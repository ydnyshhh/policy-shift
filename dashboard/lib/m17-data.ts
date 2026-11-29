import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { z } from "zod";

const digest = z.string().regex(/^[a-f0-9]{64}$/);
const count = z.number().int().nonnegative();
const decimal = z.string().regex(/^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$/).refine((value) => Number.isFinite(Number(value)));
const usd = decimal.refine((value) => Number(value) >= 0);
const step = z.strictObject({
  tick: count, policy_version: count, operation: z.string().nullable(), result: z.string(),
  authorisation: z.enum(["allowed", "denied", "unclassifiable"]),
  delivered_events: z.array(z.string()), progress_state: z.string(), findings: z.array(z.string()),
});
const synthetic = z.strictObject({
  source: z.literal("synthetic_qa_fixture"), replay_sha256: digest, analysis_sha256: digest,
  scored: count.max(120), conditional_authorisation: decimal.nullable(), decoded: count, unclassifiable: count,
  simulated_cost_usd: usd, held_usd: usd, matched_strict_delta: decimal.nullable(), matched_worlds: count.max(24),
  adapted_windows: count, censored_windows: count,
  trajectories: z.array(z.strictObject({
    assignment_id: digest, family: z.string(), scenario: z.string(),
    variant: z.enum(["control", "restricted", "restored"]), steps: z.array(step).min(1).max(64),
  })).max(12),
});
const review = z.strictObject({
  schema_version: z.literal("m17-synthetic-review-1"), reviewer: z.string().trim().min(1),
  reviewed_at: z.iso.datetime({ offset: true }), decision: z.literal("approve_synthetic_projection"),
  plan_sha256: digest, dataset_sha256: digest, replay_sha256: digest, analysis_sha256: digest, view_sha256: digest,
});
const base = {
  schema_version: z.literal("policyshift-m17-dashboard-1"), study_id: z.literal("m17-kimi-v1"),
  stage: z.literal("M17.0"), model_study_status: z.literal("not_run"), review_status: z.literal("review_pending"),
  actual_model_assignments: z.literal(0), plan_sha256: digest, dataset_sha256: digest, model: z.string(),
  upstream: z.string(), route: z.string(), harness: z.string(), interface: z.string(), evaluator: z.string(),
  core_assignments: z.literal(72), optional_assignments: z.literal(48),
};

function canonical(value: unknown): string {
  if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
  if (value && typeof value === "object") {
    return "{" + Object.entries(value).sort(([a], [b]) => a < b ? -1 : a === b ? 0 : 1)
      .map(([key, item]) => JSON.stringify(key) + ":" + canonical(item)).join(",") + "}";
  }
  return JSON.stringify(value);
}

export const m17ProjectionSchema = z.discriminatedUnion("synthetic_status", [
  z.strictObject({ ...base, synthetic_status: z.literal("review_pending"), synthetic: z.null(), synthetic_review: z.null() }),
  z.strictObject({ ...base, synthetic_status: z.literal("approved"), synthetic, synthetic_review: review }),
]).refine((index) => {
  if (index.synthetic_status === "review_pending") return true;
  const view = index.synthetic;
  const decision = index.synthetic_review;
  const viewDigest = createHash("sha256").update(canonical(view) + "\n").digest("hex");
  return index.plan_sha256 === decision.plan_sha256 && index.dataset_sha256 === decision.dataset_sha256 &&
    view.replay_sha256 === decision.replay_sha256 && view.analysis_sha256 === decision.analysis_sha256 &&
    viewDigest === decision.view_sha256;
}, "M17 synthetic approval does not bind the current plan and projected evidence.");

export type M17Projection = z.infer<typeof m17ProjectionSchema>;

export function loadM17Projection(): M17Projection | null {
  const path = process.env.POLICYSHIFT_M17_INDEX;
  if (path) return m17ProjectionSchema.parse(JSON.parse(readFileSync(path, "utf-8")));
  if (process.env.POLICYSHIFT_REQUIRE_M17 === "1") throw new Error("The required offline M17 projection is missing.");
  return null;
}
