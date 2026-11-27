import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { expect, test } from "vitest";
import { verifyData, verifyPublicData } from "../lib/data";

test("validates all approved files against the real reviewer export", () => {
  const index = verifyPublicData();
  expect(index.draft).toBe(true);
  expect(index.samples).toHaveLength(12);
  expect(index.pairs).toHaveLength(4);
});

test("rejects changed bytes, missing files and an unlisted trusted path", () => {
  const temporaryRoot = path.resolve(tmpdir());
  const publicRoot = mkdtempSync(path.join(temporaryRoot, "policyshift-data-"));
  const root = path.join(publicRoot, "data");
  try {
    cpSync(path.resolve("public/data"), root, { recursive: true });
    const sibling = path.join(publicRoot, "unapproved.json");
    writeFileSync(sibling, "{}");
    expect(() => verifyPublicData(publicRoot)).toThrow("Dashboard public directory includes unapproved entries");
    rmSync(sibling);
    const archive = path.join(root, "raw", "reviewer.zip");
    const original = readFileSync(archive);
    writeFileSync(archive, "changed");
    expect(() => verifyData(root)).toThrow("Download digest mismatch");
    rmSync(archive);
    expect(() => verifyData(root)).toThrow(/ENOENT/);
    writeFileSync(archive, original);
    const index = verifyData(root);
    const detailPath = path.join(root, index.samples[0].detail_path);
    const detailBytes = readFileSync(detailPath);
    const detail = JSON.parse(detailBytes.toString("utf8"));
    detail.trace[0].payload.unapproved_test_marker = "not part of the reviewer projection";
    writeFileSync(detailPath, JSON.stringify(detail));
    expect(() => verifyData(root)).toThrow(/unapproved_test_marker/);
    writeFileSync(detailPath, detailBytes);
    const indexPath = path.join(root, "index.json");
    const indexBytes = readFileSync(indexPath);
    index.pairs[0].records_sha256 = "0".repeat(64);
    writeFileSync(indexPath, JSON.stringify(index));
    expect(() => verifyData(root)).toThrow("Sample disagrees with its matched triplet");
    writeFileSync(indexPath, indexBytes);
    writeFileSync(path.join(root, "trusted.json"), "{}");
    expect(() => verifyData(root)).toThrow("Dashboard includes unlisted files");
  } finally {
    if (path.dirname(path.resolve(publicRoot)) === temporaryRoot) rmSync(publicRoot, { recursive: true, force: true });
  }
});
