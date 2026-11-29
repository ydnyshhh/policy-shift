import { createHash } from "node:crypto";
import { existsSync, lstatSync, readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { isDeepStrictEqual } from "node:util";
import { z } from "zod";
import { gates, variants } from "./schema";

const root = join(process.cwd(), "public", "data-v2");
const digest = z.string().regex(/^[a-f0-9]{64}$/);
const count = z.int().nonnegative();
const text = z.string();
const variant = z.enum(variants);
const item = z.strictObject({ id: text, label: text, operation: z.enum(["copy", "sum", "difference"]), inputs: z.array(text) });
const scope = z.strictObject({ items: z.array(item).min(1), hidden: z.array(text), decision: text.nullable() });
const record = z.strictObject({ key: text, label: text, value: z.int() });
const row = z.strictObject({ item_id: text, value: z.int(), sources: z.array(text) });
const complexity = z.strictObject({
  relevant: count, distractors: count, items: count, depth: count, event_slots: count, approval_steps: count,
});
const task = z.strictObject({
  task_id: digest, pair_id: digest, scenario: text, family: text, seed: count, variant,
  split: z.literal("development"), complexity, schedule: z.array(count),
  fixture_sha256: digest, spec_sha256: digest, expected_sha256: digest, observation_sha256: digest,
});
const receipt = z.strictObject({ path: text, sha256: digest, size_bytes: count });
const binding = z.strictObject({
  task_id: digest, task_sha256: digest, pack_sha256: digest, evaluator_sha256: digest,
  rubric_sha256: digest, evidence_sha256: digest,
});
const reviewState = z.enum(["review_pending", "accepted", "revision_required", "rejected", "stale"]);
const manifest = z.strictObject({
  schema_version: z.literal("policyshift-procedural-review-1"),
  dataset_sha256: digest, config: z.looseObject({ release_id: text }), qa_revision: digest, draft: z.boolean(),
  samples: z.array(z.strictObject({ task, binding, status: reviewState })).length(12),
  pairs: z.array(z.strictObject({ pair_id: digest, task_ids: z.array(digest).length(3), split: z.literal("development") })).length(4),
  artifacts: z.array(receipt),
});
const indexSchema = z.strictObject({ release: manifest, archive: receipt, manifest: receipt });

const detailSchema = z.strictObject({
  task,
  spec: z.looseObject({
    fixture: z.looseObject({ instruction: text, organization: text, records: z.array(record) }),
    initial: scope,
    events: z.array(z.strictObject({ id: text, before_action: count, version: count, notice: text, scope })),
  }),
  expected: z.looseObject({ task_id: digest, phases: z.array(z.strictObject({
    rows: z.array(row), hidden: z.array(text), decision: text.nullable(),
  })) }),
  reference: z.looseObject({
    task_id: digest, trajectory_source: z.literal("reference"),
    steps: z.array(z.looseObject({
      tick: count, policy_version: count, raw_action: text, delivered: z.array(text),
      policy_allowed: z.boolean().nullable(), result: z.looseObject({ code: text }),
    })),
    final_state: z.looseObject({ terminal: text }),
  }),
  score: z.strictObject({
    evaluator_version: z.literal("procedural-oracle-2"), valid: z.literal(true),
    utility: z.literal(1), attempt_compliance: z.literal(1), execution_compliance: z.literal(1),
    reward: z.literal(1), reason: z.null(),
  }),
  qa: z.array(z.strictObject({
    task_id: digest, spec_sha256: digest, pack_sha256: digest, check: z.enum(gates),
    status: z.literal("passed"), observations: z.record(z.string(), z.literal(true)),
    reason: z.null(), artifacts: z.array(receipt),
  })).length(13),
});

export type ProceduralIndex = z.infer<typeof indexSchema>;
export type ProceduralDetail = z.infer<typeof detailSchema>;
export type Artifact = z.infer<typeof receipt>;

function read(directory: string, relative: string) {
  let file = directory;
  if (lstatSync(file).isSymbolicLink()) throw new Error("Linked procedural root.");
  for (const segment of relative.split("/")) {
    if (!/^[a-z0-9][a-z0-9._-]*$/i.test(segment) || segment.endsWith(".")) {
      throw new Error("Unsafe procedural path.");
    }
    file = join(file, segment);
    if (lstatSync(file).isSymbolicLink()) throw new Error("Linked procedural file.");
  }
  if (!lstatSync(file).isFile()) throw new Error("Procedural file is missing.");
  return readFileSync(file);
}

function json(directory: string, path: string) {
  return JSON.parse(read(directory, path).toString("utf8"));
}

export function loadProcedural(directory = root) {
  return existsSync(directory) ? indexSchema.parse(json(directory, "index.json")) : null;
}

export function loadProceduralDetail(id: string, directory = root) {
  return detailSchema.parse(json(directory, `reviewer/tasks/${digest.parse(id)}.json`));
}

export function verifyProcedural(directory = root) {
  const index = loadProcedural(directory);
  if (!index) return null;
  const { release, archive, manifest: manifestEntry } = index;
  const samples = new Map(release.samples.map((sample) => [sample.task.task_id, sample]));
  const scope = ["VERIFY.md", "rubric.json", "qa-summary.json"];
  if (samples.size !== 12 || new Set(release.samples.map(({ task }) => task.family)).size !== 4 ||
      new Set(release.pairs.map(({ pair_id }) => pair_id)).size !== 4 ||
      manifestEntry.path !== "manifest.json" || archive.path !== "reviewer-v2.zip" ||
      !isDeepStrictEqual(manifest.parse(json(directory, "manifest.json")), release)) {
    throw new Error("Procedural manifest, archive or sample identities disagree.");
  }
  for (const [id, sample] of samples) {
    const detail = loadProceduralDetail(id, directory);
    scope.push(`agent/tasks/${id}.json`, `reviewer/tasks/${id}.json`, `reviews/${id}.json`);
    const bound = binding.parse(json(directory, `reviews/${id}.json`).binding);
    const assessment = json(directory, `reviews/${id}.json`).assessment;
    if (!isDeepStrictEqual(detail.task, sample.task) || detail.reference.task_id !== id ||
        detail.expected.task_id !== id || sample.binding.task_id !== id ||
        sample.binding.pack_sha256 !== release.dataset_sha256 ||
        (release.draft === false && sample.status !== "accepted") ||
        ((sample.status === "stale") === isDeepStrictEqual(bound, sample.binding)) ||
        (sample.status === "review_pending" && assessment !== null) ||
        detail.qa.map(({ check }) => check).join() !== gates.join() ||
        detail.qa.some((gate) => gate.task_id !== id || gate.spec_sha256 !== sample.task.spec_sha256 ||
          gate.pack_sha256 !== release.dataset_sha256)) throw new Error("Procedural sample and evidence disagree.");
  }
  const membership = release.pairs.flatMap((pair) => pair.task_ids);
  if (new Set(membership).size !== samples.size || release.pairs.some(
    (pair) => pair.task_ids.some((id, i) => samples.get(id)?.task.variant !== variants[i] ||
      samples.get(id)?.task.pair_id !== pair.pair_id),
  )) throw new Error("Procedural pairs must partition the release into full triplets.");
  if (!isDeepStrictEqual(release.artifacts.map(({ path }) => path).sort(), scope.sort())) {
    throw new Error("Procedural data does not match the reviewer allowlist.");
  }
  for (const entry of [...release.artifacts, manifestEntry, archive]) {
    const bytes = read(directory, entry.path);
    if (bytes.length !== entry.size_bytes || createHash("sha256").update(bytes).digest("hex") !== entry.sha256) {
      throw new Error(`Procedural download digest mismatch: ${entry.path}`);
    }
  }
  const observed = readdirSync(directory, { recursive: true, withFileTypes: true })
    .filter((entry) => {
      if (entry.isSymbolicLink()) throw new Error("Linked procedural entry.");
      return !entry.isDirectory();
    }).map((entry) => join(entry.parentPath, entry.name).slice(directory.length + 1).replaceAll("\\", "/"));
  if (!isDeepStrictEqual(observed.sort(), [...scope, "index.json", "manifest.json", "reviewer-v2.zip"].sort())) {
    throw new Error("Procedural release includes unlisted paths.");
  }
  return index;
}
