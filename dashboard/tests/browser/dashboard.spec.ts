import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { loadIndex } from "../../lib/data";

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

test("mobile pages stay inside the viewport and every sample route resolves", async ({ page, request }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  for (const route of ["/", "/samples/", "/qa/", "/downloads/"]) {
    await page.goto(`${prefix}${route}`);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  }
  for (const sample of loadIndex().samples) {
    const url = `${prefix}/samples/${sample.task_id}/`;
    const response = await request.get(url);
    expect(response.ok()).toBe(true);
    expect(await response.text()).toContain("Reviewer-only ground truth");
  }
  await page.goto(`${prefix}/samples/${loadIndex().samples[0].task_id}/`);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});
