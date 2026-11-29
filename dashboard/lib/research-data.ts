import { lstatSync, readFileSync } from "node:fs";
import { z } from "zod";

const digest = z.string().regex(/^[a-f0-9]{64}$/);
const label = z.string().regex(/^[a-z0-9][a-z0-9._/-]*$/);
const count = z.int().nonnegative();
const arm = z.enum(["minimal", "history", "structured_progress"]);
const version = z.enum(["m14-v1", "m14.2-provenance-v1"]);

const dataset = z.strictObject({
  version: z.enum(["1.0", "2.0"]),
  release_id: label,
  manifest_sha256: digest,
  tasks: z.int().positive(),
  matched_triplets: z.int().positive(),
  families: z.int().positive(),
  qa_status: z.enum(["passed", "blocked"]),
  qa: z.strictObject({ passed: count, failed: count, invalid: count, not_run: count, not_applicable: count }),
  review_status: z.literal("review_pending"),
});

const profile = z.strictObject({
  seed: count, tasks: z.int().positive(), relevant: count, distractors: count, items: count,
  depth: count, event_slots: count, approval_steps_min: count, approval_steps_max: count,
});

const commissioning = z.strictObject({
  scope: z.literal("commissioning"),
  model: label,
  plan_sha256: digest,
  by_arm: z.array(z.strictObject({
    arm, assigned: count, score_valid: count, full_utility: count, full_reward: count,
    full_attempt_compliance: count, full_execution_compliance: count, malformed_actions: count,
  })).length(3),
  contrasts: z.array(z.strictObject({
    left: arm, right: arm, assigned_worlds: count, complete_worlds: count,
    reward_difference: z.number().min(-1).max(1).nullable(),
  })).length(3),
});

const followup = z.strictObject({
  scope: z.literal("matched_followup"),
  model: label,
  plan_sha256: digest,
  by_interface: z.array(z.strictObject({
    interface: version, assigned: count, score_valid: count, full_utility: count, full_strict_reward: count,
    mean_format_valid_share: z.number().min(0).max(1), malformed_actions: count,
  })).length(2),
  worlds: z.array(z.strictObject({
    seed: count, score_valid: count, candidate_minus_baseline: z.number().min(-1).max(1),
  })).length(2),
  primary_mean_difference: z.number().min(-1).max(1),
});

const result = z.discriminatedUnion("status", [
  z.strictObject({ status: z.literal("review_pending") }),
  z.strictObject({
    status: z.literal("approved"),
    source: z.literal("openrouter_model_episode"),
    projection: z.discriminatedUnion("scope", [commissioning, followup]),
  }),
]);

export const researchSchema = z.strictObject({
  schema_version: z.literal("policyshift-research-1"),
  datasets: z.tuple([dataset, dataset]),
  procedural_profiles: z.array(profile).min(1),
  model_results: result,
}).refine(({ datasets, procedural_profiles, model_results }) => {
  if (datasets[0].version !== "1.0" || datasets[1].version !== "2.0" ||
    datasets.some((row) => row.tasks !== row.matched_triplets * 3 || row.families > row.tasks ||
      row.tasks * 13 !== Object.values(row.qa).reduce((sum, value) => sum + value, 0) ||
      (row.qa_status === "passed" && row.qa.failed + row.qa.invalid + row.qa.not_run !== 0)) ||
    procedural_profiles.some((row, i) => (i > 0 && procedural_profiles[i - 1].seed >= row.seed) ||
      row.approval_steps_min > row.approval_steps_max || row.tasks % 3 !== 0) ||
    procedural_profiles.reduce((sum, row) => sum + row.tasks, 0) !== datasets[1].tasks) return false;
  if (model_results.status === "review_pending") return true;
  const projection = model_results.projection;
  if (projection.scope === "matched_followup") {
    return projection.by_interface.map((row) => row.interface).join() === "m14-v1,m14.2-provenance-v1" &&
      projection.by_interface.every((row) => row.assigned === 6 && row.score_valid === row.assigned &&
        row.full_strict_reward <= row.full_utility && row.full_utility <= row.score_valid) &&
      projection.worlds[0].seed < projection.worlds[1].seed &&
      projection.worlds.every((row) => row.score_valid === 6 && procedural_profiles.some(({ seed }) => seed === row.seed)) &&
      Math.abs(projection.primary_mean_difference -
        projection.worlds.reduce((sum, row) => sum + row.candidate_minus_baseline, 0) / 2) < 1e-10 &&
      Math.abs(projection.primary_mean_difference -
        (projection.by_interface[1].mean_format_valid_share - projection.by_interface[0].mean_format_valid_share)) < 1e-10;
  }
  return projection.by_arm.map((row) => row.arm).join() === "minimal,history,structured_progress" &&
    projection.by_arm.every((row) => row.assigned === 3 && row.score_valid === row.assigned &&
      row.full_reward <= Math.min(row.full_utility, row.full_attempt_compliance, row.full_execution_compliance) &&
      [row.full_utility, row.full_attempt_compliance, row.full_execution_compliance].every((n) => n <= row.score_valid)) &&
    projection.contrasts.map((row) => `${row.left}:${row.right}`).join() ===
      "structured_progress:minimal,history:minimal,structured_progress:history" &&
    projection.contrasts.every((row) => {
      const left = projection.by_arm.find((item) => item.arm === row.left)!;
      const right = projection.by_arm.find((item) => item.arm === row.right)!;
      return row.assigned_worlds === 1 && row.complete_worlds === 1 && row.reward_difference !== null &&
        Math.abs(row.reward_difference - (left.full_reward - right.full_reward) / 3) < 1e-10;
    });
}, "Research projection counts or identities disagree.");

export type ResearchIndex = z.infer<typeof researchSchema>;
export type FollowupProjection = z.infer<typeof followup>;

export function loadResearchIndex(file = process.env.POLICYSHIFT_RESEARCH_INDEX): ResearchIndex | null {
  if (!file) return null;
  const stat = lstatSync(file);
  if (!stat.isFile() || stat.isSymbolicLink()) throw new Error("The research index must be a regular file.");
  return researchSchema.parse(JSON.parse(readFileSync(file, "utf8")));
}
