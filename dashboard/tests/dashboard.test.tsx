import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, test } from "vitest";
import { Explorer } from "../components/explorer";
import { Badge, JsonPreview, ReadinessNotice } from "../components/ui";
import { loadIndex } from "../lib/data";
import { ratio, summarize } from "../lib/metrics";
import failure from "./fixtures/critical-gate.json";

afterEach(cleanup);

describe("dashboard evidence", () => {
  test("derives scope and counts from the actual reviewer projection", () => {
    const index = loadIndex();
    expect(summarize(index)).toEqual({ generated: 24, curated: 12, pairs: 4, families: 4,
      qaPassed: 312, qaExecuted: 312, references: 12, fullReward: 12, pendingReviews: 12 });
    render(<ReadinessNotice index={index} />);
    expect(screen.getByText("Manual review pending")).toBeTruthy();
    expect(screen.getByText("Automated QA passed")).toBeTruthy();
  });

  test("a critical failure blocks readiness even if an older claim says passed", () => {
    const index = loadIndex();
    const gate = index.qa.gates.find((entry) => entry.check_id === failure.gate)!;
    gate.counts.passed -= failure.failed;
    gate.counts.failed += failure.failed;
    render(<ReadinessNotice index={index} />);
    expect(screen.getByText("Critical QA blocked")).toBeTruthy();
    expect(screen.queryByText("Automated QA passed")).toBeNull();
  });

  test("null observations and empty denominators are explicit", () => {
    render(<><Badge state="not_run" /><JsonPreview value={null} /></>);
    expect(screen.getAllByText("Not run")).toHaveLength(2);
    expect(ratio(0, 0)).toBe("N/A");
  });
});

test("sample explorer searches, filters, sorts and resets actual rows", () => {
  render(<Explorer samples={loadIndex().samples} />);
  expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(13);
  fireEvent.change(screen.getByLabelText("Family"), { target: { value: "data_processing" } });
  fireEvent.change(screen.getByLabelText("Variant"), { target: { value: "restored" } });
  expect(screen.getByRole("status").textContent).toBe("1 of 12 samples");
  expect(screen.getByRole("link", { name: "Field minimisation, restored" })).toBeTruthy();
  fireEvent.change(screen.getByLabelText("Search samples"), { target: { value: "unlisted scenario" } });
  expect(screen.getByRole("heading", { name: "No matching samples" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Reset filters" }));
  fireEvent.change(screen.getByLabelText("Sort by"), { target: { value: "actions" } });
  const first = within(screen.getByRole("table")).getAllByRole("row")[1];
  expect(within(first).getByText("13 / 32")).toBeTruthy();
});
