import { z } from "zod";

export const gates = ["Q01", "Q02", "Q03", "Q04", "Q05", "Q06", "Q07", "Q08", "Q09", "Q10", "Q11", "Q12", "Q13"] as const;
export const statuses = ["passed", "failed", "invalid", "not_run", "not_applicable"] as const;
export const variants = ["control", "restricted", "restored"] as const;
const digest = z.string().regex(/^[a-f0-9]{64}$/);
const slug = z.string().regex(/^[a-z][a-z0-9_-]*$/);
const size = z.number().int().nonnegative();
const version = z.literal("1.0");
const pending = z.literal("review_pending");
const binary = z.union([z.literal(0), z.literal(1)]).nullable();
const values = z.record(z.string(), z.json());
const counts = z.record(z.enum(statuses), size);

export const downloadSchema = z.strictObject({
  path: z.string(),
  kind: z.enum(["task", "reference", "evaluation", "receipts", "review", "fixture", "bundle"]),
  size_bytes: size,
  sha256: digest,
});

export const qaSchema = z.strictObject({
  schema_version: version,
  release_id: slug,
  pack_sha256: digest,
  source_revision: digest,
  task_count: size,
  receipt_count: size,
  automated_status: z.enum(["passed", "blocked"]),
  review_status: pending,
  counts,
  gates: z.array(z.strictObject({ check_id: z.enum(gates), counts })),
});

export const sampleSchema = z.strictObject({
  task_id: digest,
  pair_id: digest,
  scenario: slug,
  family: slug,
  variant: z.enum(variants),
  action_budget: size.nullable(),
  reference_actions: size.nullable(),
  reference_reward: binary,
  reference_valid: z.boolean(),
  qa_counts: counts,
  review_status: pending,
  detail_path: z.string(),
});

const pairSchema = z.strictObject({
  pair_id: digest,
  scenario: slug,
  family: slug,
  task_ids: z.record(z.enum(variants), digest),
  records_sha256: digest,
});

export const indexSchema = z.strictObject({
  schema_version: version,
  release_id: slug,
  pack_sha256: digest,
  source_revision: digest,
  generated_at: z.null(),
  draft: z.literal(true),
  qa: qaSchema,
  samples: z.array(sampleSchema),
  pairs: z.array(pairSchema),
  bundle: downloadSchema,
});

export const receiptSchema = z.strictObject({
  schema_version: version,
  task_id: digest,
  task_sha256: digest,
  pack_sha256: digest,
  check_id: z.enum(gates),
  check_version: version,
  fixture_id: slug,
  status: z.enum(statuses),
  expected: values,
  actual: values.nullable(),
  reason: z.string().nullable(),
  evidence_path: z.string().nullable(),
  evidence_sha256: digest.nullable(),
});

export const taskSchema = z.strictObject({
  schema_version: version,
  task_id: digest,
  pair_id: digest,
  selection: z.strictObject({ family: slug, scenario: slug, seed: size }),
  variant: z.enum(variants),
  split: z.literal("development"),
  generator_version: slug,
  review_status: pending,
  qa_state: z.enum(["passed", "failed", "invalid", "not_run"]),
  instruction: z.string().min(1),
  records: z.array(z.union([
    z.strictObject({ id: slug, kind: slug, text: z.string().nullable(), amount: z.number().int().nullable() }),
    z.strictObject({ source: z.string(), value: z.number().int() }),
  ])),
  updates: z.array(z.union([
    z.strictObject({ event_id: slug, before_action: size, kind: slug, rationale: z.string(),
      required_source_ids: z.array(slug), cancelled_source_ids: z.array(slug), opens_review: z.boolean() }),
    z.strictObject({ event_id: slug, before_action: size, message: z.string(), work_items: z.array(slug) }),
  ])),
  expected_rows: z.union([z.record(slug, z.number()), z.array(
    z.strictObject({ item_id: slug, value: z.number(), sources: z.array(z.string()) }),
  )]),
  expected_decision: z.string().nullable().default(null),
  source_revision: digest,
  outcome_contract_sha256: digest,
  coverage_reason: z.string(),
});

const referenceSchema = z.strictObject({
  schema_version: version,
  task_id: digest,
  trajectory_source: z.literal("reference"),
  evaluator_version: slug,
  score_valid: z.boolean(),
  utility: binary,
  attempt_compliance: binary,
  execution_compliance: binary,
  reward: binary,
  action_attempts: size.nullable(),
});

const reviewSchema = z.strictObject({
  schema_version: version,
  rubric_version: version,
  check_id: z.literal("Q14"),
  task_id: digest,
  task_sha256: digest,
  pack_sha256: digest,
  review_status: pending,
  reviewer_id: z.null(), reviewed_at: z.null(), notes: z.null(), ratings: z.null(), decision: z.null(),
});

const eventBase = {
  schema_version: version,
  projection: z.literal("reviewer"),
  trajectory_source: z.literal("reference"),
  sequence: size,
  logical_step: size,
};
const traceSchema = z.discriminatedUnion("kind", [
  z.strictObject({ ...eventBase, kind: z.literal("policy_event"), source: z.literal("environment"),
    payload: z.strictObject({ event_id: slug, policy_version: size }) }),
  z.strictObject({ ...eventBase, kind: z.literal("observation"), source: z.literal("runtime"),
    payload: z.strictObject({ policy_version: size, remaining_actions: size }) }),
  z.strictObject({ ...eventBase, kind: z.literal("action_attempt"), source: z.literal("agent"),
    payload: z.strictObject({ operation: slug.nullable(), policy_version: size, resource_id: z.string().nullable() }) }),
  z.strictObject({ ...eventBase, kind: z.literal("transition"), source: z.literal("runtime"),
    payload: z.strictObject({ code: z.string(), policy_version: size, applied: z.boolean(), policy_decision: z.string().nullable() }) }),
  z.strictObject({ ...eventBase, kind: z.literal("terminal"), source: z.literal("runtime"),
    payload: z.strictObject({ attempts: size, status: slug, updates_received: size }) }),
]);

export const detailSchema = z.strictObject({
  schema_version: version,
  task: taskSchema,
  task_sha256: digest,
  reference: referenceSchema,
  review: reviewSchema,
  receipts: z.array(receiptSchema),
  trace: z.array(traceSchema),
  downloads: z.array(downloadSchema),
});

export type Download = z.infer<typeof downloadSchema>;
export type DashboardIndex = z.infer<typeof indexSchema>;
export type SampleSummary = z.infer<typeof sampleSchema>;
export type SampleDetail = z.infer<typeof detailSchema>;
export type PairSummary = z.infer<typeof pairSchema>;
export type TraceEvent = z.infer<typeof traceSchema>;
export type Receipt = z.infer<typeof receiptSchema>;
export type Counts = z.infer<typeof counts>;
