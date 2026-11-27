import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { ReferenceScore } from "../components/reference-score";
import { Timeline } from "../components/timeline";
import { compareTriplet } from "../lib/comparison";
import { loadIndex, loadSample } from "../lib/data";
import { variants } from "../lib/schema";

afterEach(cleanup);

test("diffs actual revised objectives and keeps missing fields distinct from zero", () => {
  const index = loadIndex();
  const pair = index.pairs.find(({ scenario }) => scenario === "scope_revision")!;
  const results = variants.map((variant) => {
    const sample = index.samples.find(({ task_id }) => task_id === pair.task_ids[variant])!;
    return loadSample(sample);
  });
  const sections = compareTriplet(results);
  expect(sections[1].rows.find(({ name }) => name === "annex · value")).toEqual({
    name: "annex · value", values: [5, undefined, 5], changed: [false, true, false],
  });
  expect(sections[1].rows.find(({ name }) => name === "checklist · sources")?.values)
    .toEqual([undefined, ["checklist-sheet.items"], ["checklist-sheet.items"]]);
});

test("an invalid recorded score suppresses numeric results", () => {
  const { reference } = loadSample(loadIndex().samples[0]);
  render(<ReferenceScore reference={{ ...reference, score_valid: false }} />);
  expect(screen.getByText("Score invalid")).toBeTruthy();
  expect(screen.getAllByText("N/A")).toHaveLength(4);
  expect(screen.queryByText("Score valid")).toBeNull();
});

test("an unavailable timeline has an explicit state", () => {
  render(<Timeline events={[]} />);
  expect(screen.getByRole("heading", { name: "No reference events available" })).toBeTruthy();
  expect(screen.getByText("No execution results recorded")).toBeTruthy();
});
