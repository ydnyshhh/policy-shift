import { mkdtempSync, rmdirSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import Experiments from "../app/experiments/page";
import { researchSchema } from "../lib/research-data";

const digest = "9".repeat(64);
const qa = (passed: number) => ({ passed, failed: 0, invalid: 0, not_run: 0, not_applicable: 0 });

function fixture() {
  return {
    schema_version: "policyshift-research-1",
    datasets: [
      { version: "1.0", release_id: "synthetic-v1", manifest_sha256: digest, tasks: 3,
        matched_triplets: 1, families: 1, qa_status: "passed", qa: qa(39), review_status: "review_pending" },
      { version: "2.0", release_id: "synthetic-v2", manifest_sha256: digest, tasks: 6,
        matched_triplets: 2, families: 1, qa_status: "passed", qa: qa(78), review_status: "review_pending" },
    ],
    procedural_profiles: [101, 102].map((seed) => ({
      seed, tasks: 3, relevant: 3, distractors: 0, items: 2, depth: 1, event_slots: 2,
      approval_steps_min: 0, approval_steps_max: 1,
    })),
    model_results: { status: "review_pending" },
  };
}

function renderFixture(data: unknown) {
  const root = mkdtempSync(join(tmpdir(), "policyshift-research-"));
  const file = join(root, "index.json");
  writeFileSync(file, JSON.stringify(data));
  vi.stubEnv("POLICYSHIFT_RESEARCH_INDEX", file);
  try {
    render(<Experiments />);
  } finally {
    unlinkSync(file);
    rmdirSync(root);
  }
}

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

test("displays projected dataset counts and a pending results state", () => {
  renderFixture(fixture());
  const datasets = within(screen.getByRole("table", { name: "Dataset versions" }));
  expect(datasets.getByRole("row", { name: /synthetic-v2/ }).textContent).toContain("78 / 78");
  expect(within(screen.getByRole("table", { name: "Procedural difficulty profiles" }))
    .getByRole("row", { name: /^102/ }).textContent).toContain("0–1");
  expect(screen.getByText(/withheld pending review/)).toBeTruthy();
  expect(screen.queryByRole("table", { name: "Follow-up outcomes by interface" })).toBeNull();
});

test("renders approved follow-up shape using synthetic component test data", () => {
  const componentFixture = {
    ...fixture(),
    model_results: {
      status: "approved", source: "openrouter_model_episode",
      projection: {
        scope: "matched_followup", model: "synthetic-test-fixture", plan_sha256: digest,
        by_interface: [
          { interface: "m14-v1", assigned: 6, score_valid: 6, full_utility: 4,
            full_strict_reward: 3, mean_format_valid_share: 0.8, malformed_actions: 6 },
          { interface: "m14.2-provenance-v1", assigned: 6, score_valid: 6, full_utility: 5,
            full_strict_reward: 4, mean_format_valid_share: 0.9, malformed_actions: 3 },
        ],
        worlds: [
          { seed: 101, score_valid: 6, candidate_minus_baseline: 0.15 },
          { seed: 102, score_valid: 6, candidate_minus_baseline: 0.05 },
        ],
        primary_mean_difference: 0.1,
      },
    },
  };
  renderFixture(componentFixture);
  expect(screen.getByText("90.00%")).toBeTruthy();
  expect(screen.getByText(/10.00 percentage points/)).toBeTruthy();
  expect(screen.getByRole("table", { name: "Follow-up world differences" })).toBeTruthy();
  componentFixture.model_results.projection.primary_mean_difference = 0.2;
  expect(researchSchema.safeParse(componentFixture).success).toBe(false);
});

test("rejects private or inconsistent fields in a pending projection", () => {
  const data = fixture();
  expect(researchSchema.safeParse(data).success).toBe(true);
  expect(researchSchema.safeParse({
    ...data, model_results: { ...data.model_results, raw_response: "synthetic negative control" },
  }).success).toBe(false);
  data.datasets[0].qa.passed -= 1;
  expect(researchSchema.safeParse(data).success).toBe(false);
});

test("shows independently approved synthetic study fixtures together", () => {
  const arm = (label: string, assignments: number) => ({
    label, assignments, full_utility: assignments, full_strict_reward: 0,
    full_frozen_attempt_compliance: 0, full_execution_compliance: assignments,
    decoded_actions: 10, denied_actions: 0, unclassifiable_actions: 2,
    mean_episode_format_valid_share: 0.8, prompt_tokens: 100, completion_tokens: 20, settled_usd: "0",
  });
  const common = {
    source: "synthetic_qa_fixture", plan_sha256: digest, model: "synthetic-test-fixture",
    upstream_model: "synthetic-test-fixture", route: "local", scenario: "field_minimisation",
    settled_usd: "0", primary_value: 0, limitations: ["Synthetic display qualification."],
  };
  const m14 = {
    study_id: "M14", status: "approved", study: { ...common, study_id: "M14", worlds: 1,
      assignments: 9, primary_metric: "strict_reward", arms: ["minimal", "history", "structured_progress"].map(
        (label) => arm(label, 3),
      ), comparisons: [{ label: "structured_progress minus minimal", value: 0 }],
    },
  };
  const m142 = {
    study_id: "M14.2", status: "approved", study: { ...common, study_id: "M14.2", worlds: 2,
      assignments: 12, primary_metric: "mean_episode_format_valid_share",
      arms: [arm("m14-v1", 6), arm("m14.2-provenance-v1", 6)],
      comparisons: [{ label: "Synthetic first world", value: 0 }, { label: "Synthetic second world", value: 0 }],
    },
  };
  renderFixture({ ...fixture(), studies: [m14, m142] });
  expect(screen.getByRole("table", { name: "M14 study metrics" })).toBeTruthy();
  expect(screen.getByRole("table", { name: "M14.2 study metrics" })).toBeTruthy();
  expect(screen.getAllByText(/Synthetic QA fixture/)).toHaveLength(2);
  expect(researchSchema.safeParse({ ...fixture(), studies: [m14, m14] }).success).toBe(false);
});
