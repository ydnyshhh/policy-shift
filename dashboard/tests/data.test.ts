import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { expect, test } from "vitest";
import { verifyData } from "../lib/data";

test("validates all approved files against the real reviewer export", () => {
  const index = verifyData();
  expect(index.draft).toBe(true);
  expect(index.samples).toHaveLength(12);
});

test("rejects changed bytes, missing files and an unlisted trusted path", () => {
  const temporaryRoot = path.resolve(tmpdir());
  const root = mkdtempSync(path.join(temporaryRoot, "policyshift-data-"));
  try {
    cpSync(path.resolve("public/data"), root, { recursive: true });
    const archive = path.join(root, "raw", "reviewer.zip");
    const original = readFileSync(archive);
    writeFileSync(archive, "changed");
    expect(() => verifyData(root)).toThrow("Download digest mismatch");
    rmSync(archive);
    expect(() => verifyData(root)).toThrow(/ENOENT/);
    writeFileSync(archive, original);
    writeFileSync(path.join(root, "trusted.json"), "{}");
    expect(() => verifyData(root)).toThrow("Dashboard includes unlisted files");
  } finally {
    if (path.dirname(path.resolve(root)) === temporaryRoot) rmSync(root, { recursive: true, force: true });
  }
});
