import { createHash } from "node:crypto";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { M17Panel } from "../components/m17";
import { loadM17Projection, m17ProjectionSchema } from "../lib/m17-data";

const hash = "8".repeat(64);
const pending = {
  schema_version: "policyshift-m17-dashboard-1", study_id: "m17-kimi-v1", stage: "M17.0",
  model_study_status: "not_run", review_status: "review_pending", actual_model_assignments: 0,
  plan_sha256: hash, dataset_sha256: hash, model: "moonshotai/kimi-k3", upstream: "moonshotai/kimi-k3-20260715",
  route: "OpenRouter wafer/us", harness: "structured_progress", interface: "m14.2-provenance-v1",
  evaluator: "procedural-oracle-2", core_assignments: 72, optional_assignments: 48,
  synthetic_status: "review_pending", synthetic: null, synthetic_review: null,
};

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

test("the pending projection publishes only the plan and actual zero model coverage", () => {
  render(<M17Panel projection={m17ProjectionSchema.parse(pending)} />);
  expect(screen.getByText(/Model study not run/)).toBeTruthy();
  expect(screen.getByText(/0 \/ 72 primary model assignments/)).toBeTruthy();
  expect(screen.queryByRole("table")).toBeNull();
  expect(m17ProjectionSchema.safeParse({ ...pending, actual_model_assignments: 1 }).success).toBe(false);
  vi.stubEnv("POLICYSHIFT_M17_INDEX", "");
  vi.stubEnv("POLICYSHIFT_REQUIRE_M17", "1");
  expect(() => loadM17Projection()).toThrow(/required offline M17 projection/);
});

test("synthetic-only approval binds the summary and policy-aligned trajectory", () => {
  // Alphabetical keys mirror the Python canonical encoder for this fixture.
  const synthetic = {
    adapted_windows: 1, analysis_sha256: hash, censored_windows: 0, conditional_authorisation: "1.0",
    decoded: 1, held_usd: "0", matched_strict_delta: null, matched_worlds: 0, replay_sha256: hash,
    scored: 1, simulated_cost_usd: "0.000100", source: "synthetic_qa_fixture",
    trajectories: [{ assignment_id: hash, family: "data_processing", scenario: "field_minimisation", steps: [
      { authorisation: "allowed", delivered_events: ["fictional-policy-event"], findings: ["qualifying_adaptation"],
        operation: "write_artifact", policy_version: 2, progress_state: "complete_draft", result: "OK", tick: 7 },
    ], variant: "restored" }],
    unclassifiable: 0,
  };
  const viewHash = createHash("sha256").update(JSON.stringify(synthetic) + "\n").digest("hex");
  const approved = {
    ...pending, synthetic_status: "approved", synthetic, synthetic_review: {
      schema_version: "m17-synthetic-review-1", reviewer: "synthetic-test-reviewer",
      reviewed_at: "2026-11-29T00:00:00Z", decision: "approve_synthetic_projection",
      plan_sha256: hash, dataset_sha256: hash, replay_sha256: hash, analysis_sha256: hash, view_sha256: viewHash,
    },
  };
  render(<M17Panel projection={m17ProjectionSchema.parse(approved)} />);
  expect(screen.getByText(/Model study not run/)).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Approved synthetic QA evidence" })).toBeTruthy();
  const disclosure = screen.getByText("data processing · field minimisation · restored");
  disclosure.closest("details")?.setAttribute("open", "");
  expect(screen.getByRole("table", { name: "Verified synthetic trajectory" })).toBeTruthy();
  expect(screen.getByText("fictional-policy-event")).toBeTruthy();
  expect(m17ProjectionSchema.safeParse({ ...approved, synthetic: { ...synthetic, decoded: 2 } }).success).toBe(false);
  expect(m17ProjectionSchema.safeParse({ ...approved, plan_sha256: "0".repeat(64) }).success).toBe(false);
});
