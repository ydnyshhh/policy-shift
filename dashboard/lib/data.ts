import { createHash } from "node:crypto";
import { lstatSync, readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
import { verifyProcedural } from "./procedural-data";
import { detailSchema, gates, indexSchema, statuses, taskSchema, variants } from "./schema";
import type { Counts, DashboardIndex, Download, SampleDetail, SampleSummary } from "./schema";

const defaultRoot = path.join(process.cwd(), "public", "data");

function read(root: string, relative: string): Buffer {
  const segments = relative.split("/");
  if (segments.some((part) => !/^[A-Za-z0-9_\-.]+$/.test(part) || part.endsWith("."))) {
    throw new Error(`Unsafe dashboard path: ${relative}`);
  }
  let cursor = root;
  if (lstatSync(cursor).isSymbolicLink()) throw new Error("Dashboard data root is a link.");
  for (const part of segments) {
    cursor = path.join(cursor, part);
    if (lstatSync(cursor).isSymbolicLink()) throw new Error(`Linked dashboard path: ${relative}`);
  }
  if (!lstatSync(cursor).isFile()) throw new Error(`Invalid dashboard file: ${relative}`);
  return readFileSync(cursor);
}

export function loadIndex(root = defaultRoot): DashboardIndex {
  return indexSchema.parse(JSON.parse(read(root, "index.json").toString("utf8")));
}

export function loadSample(sample: SampleSummary, root = defaultRoot) {
  if (sample.detail_path !== `tasks/${sample.task_id}.json`) throw new Error("Unapproved sample path.");
  return detailSchema.parse(JSON.parse(read(root, sample.detail_path).toString("utf8")));
}

export function verifyPublicData(root = path.dirname(defaultRoot)) {
  if (!lstatSync(root).isDirectory()) throw new Error("Dashboard public root must be a directory.");
  const entries = readdirSync(root, { withFileTypes: true });
  if (!entries.some((entry) => entry.name === "data" && entry.isDirectory()) ||
      entries.some((entry) => !["data", "data-v2"].includes(entry.name) || !entry.isDirectory())) {
    throw new Error("Dashboard public directory includes unapproved entries.");
  }
  if (entries.some((entry) => entry.name === "data-v2")) verifyProcedural(path.join(root, "data-v2"));
  return verifyData(path.join(root, "data"));
}

function checkDownload(root: string, download: Download, expected: Set<string>) {
  if (expected.has(download.path)) throw new Error(`Duplicate dashboard path: ${download.path}`);
  const raw = read(root, download.path);
  if (raw.length !== download.size_bytes || createHash("sha256").update(raw).digest("hex") !== download.sha256) {
    throw new Error(`Download digest mismatch: ${download.path}`);
  }
  expected.add(download.path);
  return raw;
}

function total(counts: Counts) {
  return statuses.reduce((sum, status) => sum + counts[status], 0);
}

function fixtureDigest(records: SampleDetail["task"]["records"]) {
  const normalized = records.map((record) => Object.fromEntries(
    Object.entries(record).sort(([left], [right]) => left.localeCompare(right))
      .map(([key, value]) => [key, typeof value === "string" ? value.replace(/\r\n?/g, "\n") : value]),
  ));
  return createHash("sha256").update(JSON.stringify(normalized)).digest("hex");
}

function inventory(root: string, prefix = ""): string[] {
  return readdirSync(root, { withFileTypes: true }).flatMap((entry) => {
    const name = `${prefix}${entry.name}`;
    if (entry.isDirectory()) return inventory(path.join(root, entry.name), `${name}/`);
    if (!entry.isFile() || entry.isSymbolicLink()) throw new Error(`Unapproved dashboard filesystem entry: ${name}`);
    return [name];
  });
}

export function verifyData(root = defaultRoot): DashboardIndex {
  const index = loadIndex(root);
  const { qa, samples, pairs, bundle } = index;
  if (qa.release_id !== index.release_id || qa.pack_sha256 !== index.pack_sha256 || qa.source_revision !== index.source_revision) {
    throw new Error("Dashboard data does not describe one release.");
  }
  if (qa.gates.map((gate) => gate.check_id).join() !== gates.join() || qa.task_count < samples.length ||
    qa.gates.some((gate) => total(gate.counts) !== qa.task_count) ||
    statuses.some((status) => qa.gates.reduce((acc, gate) => acc + gate.counts[status], 0) !== qa.counts[status]) ||
    qa.receipt_count !== total(qa.counts)) {
    throw new Error("Pack-wide QA totals do not reconcile.");
  }
  const expected = new Set(["index.json"]);
  const observed = Object.fromEntries(gates.map((gate) => [gate, Object.fromEntries(statuses.map((status) => [status, 0]))])) as Record<(typeof gates)[number], Counts>;
  const pairById = new Map(pairs.map((pair) => [pair.pair_id, pair]));
  if (pairById.size !== pairs.length || pairs.length * variants.length !== samples.length) {
    throw new Error("Incomplete matched triplets.");
  }
  if (bundle.kind !== "bundle" || bundle.path !== "raw/reviewer.zip") throw new Error("Unapproved reviewer bundle.");
  checkDownload(root, bundle, expected);
  for (const sample of samples) {
    const { task_id: id } = sample;
    if (expected.has(sample.detail_path)) throw new Error("Duplicate sample.");
    const detail = loadSample(sample, root);
    const { task, reference, review, receipts, trace, downloads } = detail;
    expected.add(sample.detail_path);
    const pair = pairById.get(sample.pair_id);
    if (!pair || pair.task_ids[sample.variant] !== id || pair.scenario !== sample.scenario ||
      pair.family !== sample.family || pair.records_sha256 !== fixtureDigest(task.records)) {
      throw new Error(`Sample disagrees with its matched triplet: ${id}`);
    }
    if (task.task_id !== id || task.pair_id !== sample.pair_id || task.selection.family !== sample.family ||
      task.selection.scenario !== sample.scenario || task.variant !== sample.variant || task.source_revision !== index.source_revision ||
      reference.task_id !== id || reference.reward !== sample.reference_reward || reference.score_valid !== sample.reference_valid ||
      reference.action_attempts !== sample.reference_actions || review.task_id !== id || review.task_sha256 !== detail.task_sha256 ||
      review.pack_sha256 !== index.pack_sha256 || review.review_status !== sample.review_status) {
      throw new Error(`Sample identity or reference summary disagrees: ${id}`);
    }
    if (!reference.score_valid && [reference.reward, reference.utility, reference.attempt_compliance, reference.execution_compliance].some((value) => value !== null)) {
      throw new Error(`Invalid reference has numeric scores: ${id}`);
    }
    if (receipts.map((receipt) => receipt.check_id).join() !== gates.join() || statuses.some(
      (status) => receipts.filter((receipt) => receipt.status === status).length !== sample.qa_counts[status],
    )) throw new Error(`Sample QA receipt count disagrees: ${id}`);
    if (!trace.length || trace.some((event, i) => event.sequence !== i + 1) ||
      trace.filter((event) => event.kind === "action_attempt").length !== reference.action_attempts ||
      trace.find((event) => event.kind === "observation")?.payload.remaining_actions !== sample.action_budget) {
      throw new Error(`Sample reference projection disagrees: ${id}`);
    }
    const allowed = new Map<string, Download["kind"]>([
      [`raw/tasks/${id}.json`, "task"], [`raw/downloads/${id}/reference.jsonl`, "reference"],
      [`raw/downloads/${id}/evaluation.json`, "evaluation"], [`raw/receipts/${id}.jsonl`, "receipts"],
      [`raw/reviews/${id}.json`, "review"],
    ]);
    for (const receipt of receipts) {
      observed[receipt.check_id][receipt.status]++;
      if (receipt.task_id !== id || receipt.task_sha256 !== detail.task_sha256 || receipt.pack_sha256 !== index.pack_sha256) {
        throw new Error(`Receipt has mismatched identity: ${id}`);
      }
      if (receipt.evidence_path !== null) {
        if (receipt.evidence_path !== `evidence/${id}/${receipt.check_id}.json`) throw new Error("Unapproved evidence path.");
        allowed.set(`raw/${receipt.evidence_path}`, "fixture");
        if (downloads.find((download) => download.path === `raw/${receipt.evidence_path}`)?.sha256 !== receipt.evidence_sha256) {
          throw new Error(`Receipt evidence digest disagrees: ${id}`);
        }
      }
    }
    if (downloads.length !== allowed.size) throw new Error(`Incomplete sample download list: ${id}`);
    for (const download of downloads) {
      if (allowed.get(download.path) !== download.kind) throw new Error(`Unapproved download: ${download.path}`);
      const raw = checkDownload(root, download, expected);
      const lines = (bytes: Buffer) => bytes.toString("utf8").trim().split(/\r?\n/).map((line) => JSON.parse(line));
      const records = { reference: trace, receipts };
      if ((download.kind === "reference" || download.kind === "receipts") && !isDeepStrictEqual(lines(raw), records[download.kind])) {
        throw new Error(`Projection and raw download disagree: ${download.path}`);
      }
      const snapshot = download.kind === "evaluation" ? reference : download.kind === "review" ? review : null;
      if (snapshot && !isDeepStrictEqual(JSON.parse(raw.toString("utf8")), snapshot)) {
        throw new Error(`Snapshot and raw download disagree: ${download.path}`);
      }
      if (download.kind === "task" && !isDeepStrictEqual(taskSchema.parse(JSON.parse(raw.toString("utf8"))), task)) {
        throw new Error(`Task detail and raw download disagree: ${download.path}`);
      }
    }
  }
  const sampleById = new Map(samples.map((sample) => [sample.task_id, sample]));
  for (const pair of pairs) {
    if (variants.some((variant) => {
      const member = sampleById.get(pair.task_ids[variant]);
      return member?.variant !== variant || member.pair_id !== pair.pair_id;
    })) throw new Error(`Incomplete matched triplet: ${pair.pair_id}`);
  }
  if (qa.gates.some((gate) => statuses.some((status) => observed[gate.check_id][status] > gate.counts[status]))) {
    throw new Error("Curated QA counts exceed the pack totals.");
  }
  if (!isDeepStrictEqual(inventory(root).sort(), [...expected].sort())) throw new Error("Dashboard includes unlisted files.");
  return index;
}
