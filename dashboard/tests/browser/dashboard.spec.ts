import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { loadIndex, loadSample, verifyData } from "../../lib/data";
import { loadM17Projection } from "../../lib/m17-data";
import { loadResearchIndex } from "../../lib/research-data";
import { loadProceduralDetail, loadSupplement, verifyProcedural } from "../../lib/procedural-data";

const prefix = process.env.NEXT_PUBLIC_BASE_PATH ?? "";

test("navigates samples and shows recorded QA evidence and a verified download", async ({ page }) => {
  const index = loadIndex();
  await page.goto(`${prefix}/`);
  await expect(page.getByRole("heading", { name: "Release overview" })).toBeVisible();
  await expect(page.getByText("Manual review pending", { exact: true })).toBeVisible();
  await expect(page.getByText("312 / 312", { exact: true })).toBeVisible();
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Samples" }).click();
  await page.getByLabel("Search samples").fill("field minimisation");
  await page.getByRole("combobox", { name: "Variant", exact: true }).selectOption("restricted");
  await expect(page.getByRole("status")).toContainText("1 of 12 samples");
  await page.getByRole("link", { name: "Field minimisation, restricted" }).click();
  await expect(page.getByRole("heading", { name: "Agent-visible instruction" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Reviewer-only ground truth" })).toBeVisible();
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "QA results" }).click();
  await page.getByRole("combobox", { name: "Selected task" }).selectOption({ label: "Field minimisation · restricted" });
  await page.getByText("Negative controls", { exact: true }).last().click();
  await expect(page.getByRole("heading", { name: "Observed" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Download fixture evidence" })).toBeVisible();
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Downloads" }).click();
  const event = page.waitForEvent("download");
  await page.getByRole("link", { name: "Download reviewer ZIP" }).click();
  const download = await event;
  expect(createHash("sha256").update(readFileSync(await download.path())).digest("hex")).toBe(index.bundle.sha256);
});

test("mobile pages stay inside the viewport and every generated route resolves", async ({ page, request }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  for (const route of ["/", "/samples/", "/qa/", "/pairs/", "/experiments/", "/methodology/", "/downloads/"]) {
    await page.goto(`${prefix}${route}`);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  }
  const index = loadIndex();
  for (const sample of index.samples) {
    const url = `${prefix}/samples/${sample.task_id}/`;
    const response = await request.get(url);
    expect(response.ok()).toBe(true);
    expect(await response.text()).toContain("Reviewer-only ground truth");
    const trajectory = await request.get(`${prefix}/trajectories/${sample.task_id}/`);
    expect(trajectory.ok()).toBe(true);
    expect(await trajectory.text()).toContain("Reference timeline");
  }
  for (const pair of index.pairs) {
    const response = await request.get(`${prefix}/pairs/${pair.pair_id}/`);
    expect(response.ok()).toBe(true);
    expect(await response.text()).toContain(pair.records_sha256);
  }
  for (const route of [`/samples/${index.samples[0].task_id}/`,
    `/trajectories/${index.samples[0].task_id}/`, `/pairs/${index.pairs[0].pair_id}/`]) {
    await page.goto(`${prefix}${route}`);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  }
  const missing = await page.goto(`${prefix}/pairs/unknown/`);
  expect(missing?.status()).toBe(404);
  await expect(page.getByRole("heading", { name: "Page unavailable" })).toBeVisible();
});

test("renders the verified research index with frontend data parity", async ({ page }) => {
  const index = loadResearchIndex();
  if (process.env.POLICYSHIFT_REQUIRE_RESEARCH === "1") {
    expect(index?.studies?.map((study) => study.study_id)).toEqual(["M14", "M14.2"]);
  } else {
    test.skip(!index, "Use the dedicated research-release job for required data parity.");
  }
  if (!index) return;
  await page.goto(`${prefix}/`);
  await page.getByRole("navigation").getByRole("link", { name: "Research results" }).click();
  await expect(page.getByRole("heading", { name: "Research results" })).toBeVisible();
  const versions = page.getByRole("table", { name: "Dataset versions" }).getByRole("row");
  await expect(versions).toHaveCount(index.datasets.length + 1);
  for (const [offset, version] of index.datasets.entries()) {
    const row = versions.nth(offset + 1);
    await expect(row.getByRole("rowheader")).toContainText(version.release_id);
    await expect(row.getByTitle(version.manifest_sha256)).toBeVisible();
    const counts = row.getByRole("cell");
    await expect(counts.nth(0)).toHaveText(String(version.tasks));
    await expect(counts.nth(1)).toHaveText(String(version.matched_triplets));
    await expect(counts.nth(2)).toHaveText(String(version.families));
    await expect(counts.nth(3)).toContainText(
      `${version.qa.passed} / ${Object.values(version.qa).reduce((a, b) => a + b, 0)}`,
    );
    await expect(counts.nth(4)).toHaveText("Review pending");
  }
  const profiles = page.getByRole("table", { name: "Procedural difficulty profiles" }).getByRole("row");
  await expect(profiles).toHaveCount(index.procedural_profiles.length + 1);
  for (const [offset, profile] of index.procedural_profiles.entries()) {
    const row = profiles.nth(offset + 1);
    await expect(row.getByRole("rowheader")).toHaveText(String(profile.seed));
    await expect(row.getByRole("cell")).toHaveText([
      profile.tasks, profile.relevant, profile.distractors, profile.items, profile.depth, profile.event_slots,
      `${profile.approval_steps_min}–${profile.approval_steps_max}`,
    ].map(String));
  }
  if (index.model_results.status === "review_pending") {
    if (index.studies) {
      for (const study of index.studies) {
        await expect(page.getByRole("heading", { name: new RegExp(`^${study.study_id} `) })).toBeVisible();
        if (study.status === "review_pending") {
          await expect(page.getByRole("table", { name: `${study.study_id} study metrics` })).toHaveCount(0);
        }
      }
    } else {
      await expect(page.getByText(/withheld pending review/)).toBeVisible();
      await expect(page.getByRole("table", { name: /outcomes by/ })).toHaveCount(0);
    }
  }
  const m17 = loadM17Projection();
  if (m17) {
    await expect(page.getByRole("heading", { name: "M17 Kimi K3 cross-environment study" })).toBeVisible();
    await expect(page.getByText("M17.0 offline qualification · Model study not run")).toBeVisible();
    await expect(page.getByText(/0 \/ 72 primary model assignments collected/)).toBeVisible();
    await expect(page.getByTitle(m17.plan_sha256)).toHaveText(`Frozen plan ${m17.plan_sha256.slice(0, 12)}`);
    if (m17.synthetic_status === "review_pending") {
      await expect(page.getByText("Synthetic QA results and traces are withheld pending independent review.")).toBeVisible();
      await expect(page.getByRole("table", { name: "Verified synthetic trajectory" })).toHaveCount(0);
    }
  }
});

test("verifies procedural sample, graph, trajectory, Q14 and download parity", async ({ page, request }) => {
  const index = verifyProcedural();
  const supplement = loadSupplement();
  if (process.env.POLICYSHIFT_REQUIRE_RESEARCH === "1") {
    expect(index?.release.samples).toHaveLength(12);
    expect(supplement).not.toBeNull();
  } else {
    test.skip(!index, "Use the dedicated research-release job for procedural parity.");
  }
  if (!index) return;
  expect(verifyProcedural("out/data-v2")).toEqual(index);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${prefix}/samples/`);
  await page.getByRole("navigation", { name: "Dataset version" }).getByRole("link", { name: "Procedural v2" }).click();
  await expect(page.getByRole("heading", { name: "Procedural v2 samples" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  const archive = await request.get(`${prefix}/data-v2/${index.archive.path}`);
  expect(archive.ok()).toBe(true);
  expect(createHash("sha256").update(await archive.body()).digest("hex")).toBe(index.archive.sha256);
  if (supplement) {
    const linked = await page.getByRole("link", { name: "Download QA evidence supplement" }).getAttribute("href");
    expect(linked).toBe(`${prefix}/data-v2/supplement/${supplement.archive.path}`);
    const evidence = await request.get(linked!);
    expect(evidence.ok()).toBe(true);
    expect(createHash("sha256").update(await evidence.body()).digest("hex")).toBe(supplement.archive.sha256);
  }
  for (const { task, status } of index.release.samples) {
    const detail = loadProceduralDetail(task.task_id);
    const response = await page.goto(`${prefix}/samples/${task.task_id}/`);
    expect(response?.ok()).toBe(true);
    await expect(page.getByRole("heading", { name: "Reviewer-only ground truth" })).toBeVisible();
    const graph = page.getByRole("list", { name: "Policy v0 dependency graph" }).getByRole("listitem");
    await expect(graph).toHaveCount(detail.spec.initial.items.length);
    for (const [i, item] of detail.spec.initial.items.entries()) {
      await expect(graph.nth(i)).toContainText(item.inputs.join(", "));
      await expect(graph.nth(i)).toContainText(item.operation);
    }
    await expect(page.locator("#qa details")).toHaveCount(detail.qa.length);
    if (supplement) {
      const wrongAmount = detail.qa.flatMap((gate) => gate.artifacts).find((file) => file.path.endsWith("/wrong-amount.json"))!;
      const q05 = page.locator("#receipt-Q05");
      await q05.locator("summary").click();
      const evidencePath = await q05.getByRole("link", { name: "wrong-amount.json", exact: true }).getAttribute("href");
      expect(evidencePath).toBe(`${prefix}/data-v2/supplement/${wrongAmount.path}`);
      const fixture = await request.get(evidencePath!);
      expect(fixture.ok()).toBe(true);
      expect(createHash("sha256").update(await fixture.body()).digest("hex")).toBe(wrongAmount.sha256);
      const q13 = page.locator("#receipt-Q13");
      await expect(q13.getByRole("link")).toHaveCount(0);
      await expect(q13).toContainText("Full-pack Q13 artifact outside the curated supplement");
    }
    await expect(page.locator("#qa [data-slot='badge']").last()).toHaveText(
      status === "review_pending" ? "Review pending" : new RegExp(status.replaceAll("_", " "), "i"),
    );
    const trace = await request.get(`${prefix}/trajectories/${task.task_id}/`);
    expect(trace.ok()).toBe(true);
    expect(await trace.text()).toContain("Verified scripted reference");
  }
  for (const pair of index.release.pairs) {
    await page.goto(`${prefix}/pairs/${pair.pair_id}/`);
    await expect(page.getByRole("table", { name: "Procedural matched variants" }).getByRole("row")).toHaveCount(4);
    await expect(page.getByRole("heading", { name: "Shared initial records" })).toBeVisible();
  }
});

test("compares actual matched variants and reaches the matching QA fixture", async ({ page }) => {
  await page.goto(`${prefix}/`);
  const navigation = page.getByRole("navigation", { name: "Main navigation" });
  await navigation.getByRole("link", { name: "Methodology" }).click();
  await expect(page.getByText("R = U × C_attempt × C_execution")).toBeVisible();
  await page.getByRole("link", { name: "Inspect matched triplets" }).click();
  await page.getByRole("link", { name: "Scope revision" }).click();
  await expect(page.getByRole("heading", { name: "Shared initial records" })).toBeVisible();
  await page.getByText("Inspect shared records", { exact: true }).click();
  await expect(page.getByText(/annex-sheet\.items/).first()).toBeVisible();
  const annex = page.getByRole("row").filter({ hasText: "annex · value" });
  const cells = annex.getByRole("cell");
  await expect(cells.nth(0)).toHaveText("5");
  await expect(cells.nth(1)).toContainText("Absent");
  await expect(cells.nth(1)).toContainText("Changed");
  await expect(cells.nth(2)).toHaveText("5");
  await page.getByRole("link", { name: "Q10 matched variants" }).nth(1).click();
  await expect(page).toHaveURL(/#receipt-Q10$/);
  const receipt = page.locator("#receipt-Q10");
  await receipt.getByText("Matched variants", { exact: true }).click();
  await expect(receipt.getByRole("link", { name: "Download fixture evidence" })).toBeVisible();
});

test("filters and expands recorded trajectory events and verifies raw reference bytes", async ({ page }) => {
  const sample = loadIndex().samples.find(({ scenario, variant }) =>
    scenario === "field_minimisation" && variant === "restricted")!;
  const detail = loadSample(sample);
  await page.goto(`${prefix}/samples/${sample.task_id}/`);
  await page.getByRole("link", { name: "Inspect reference trajectory" }).click();
  await expect(page.getByRole("heading", { name: "Reference trajectory" })).toBeVisible();
  await expect(page.getByText("Score valid", { exact: true })).toBeVisible();
  await page.getByRole("combobox", { name: "Event type" }).selectOption("transition");
  const attempts = detail.reference.action_attempts;
  await expect(page.getByRole("status")).toHaveText(`${attempts} of ${detail.trace.length} events`);
  await expect(page.locator(".timeline summary").getByText("Trusted policy event", { exact: true })).toHaveCount(0);
  const update = detail.trace.find((event) => event.kind === "policy_event")!;
  await page.getByRole("button", { name: "Jump to scope-update" }).click();
  const record = page.locator(`#event-${update.sequence}`);
  await expect(record.locator("summary")).toBeFocused();
  await expect(record.getByText("Policy v1", { exact: true })).toBeVisible();
  await expect(record.getByText(/"event_id": "scope-update"/)).toBeVisible();
  const downloadEvent = page.waitForEvent("download");
  await page.getByRole("link", { name: "Reference JSONL" }).click();
  const download = await downloadEvent;
  const digest = detail.downloads.find(({ kind }) => kind === "reference")?.sha256;
  expect(createHash("sha256").update(readFileSync(await download.path())).digest("hex")).toBe(digest);
  await page.getByRole("link", { name: "Q05 negative controls and result codes" }).click();
  await expect(page).toHaveURL(/#receipt-Q05$/);
  const fixture = page.locator("#receipt-Q05");
  await fixture.getByText("Negative controls", { exact: true }).click();
  await expect(fixture.getByText(/"blocked_code": "DENIED"/).last()).toBeVisible();
});

test("built data contains only approved reviewer projections and downloads", () => {
  expect(verifyData("out/data")).toEqual(verifyData());
});
