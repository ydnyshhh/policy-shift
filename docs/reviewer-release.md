# Local reviewer release and Q14

The version 2 reviewer release covers 12 synthetic development tasks in four matched triplets. Automated qualification covers all 24 tasks and requires passing Q01–Q13. The release also independently re-evaluates all 12 selected scripted references using the M10 evaluator. The earlier reviewer draft and dashboard keep their existing version 1 contracts.

## Reproduce from a clean checkout

Use Python 3.12, the pinned dependencies and new output directories. Install the locked environment with `uv sync --locked`. The following commands use the installed environment offline and need no existing research artifacts.

```console
uv run --locked --offline policyshift dataset build --config configs/generation/initial-v1.json --output artifacts/reviewer-v2/dataset
uv run --locked --offline policyshift qa run --dataset artifacts/reviewer-v2/dataset --output artifacts/reviewer-v2/qa
uv run --locked --offline python -m policyshift.reviewer --dataset artifacts/reviewer-v2/dataset --qa artifacts/reviewer-v2/qa prepare --output artifacts/reviewer-v2/records
uv run --locked --offline python -m policyshift.reviewer --dataset artifacts/reviewer-v2/dataset --qa artifacts/reviewer-v2/qa export --reviews artifacts/reviewer-v2/records --output artifacts/reviewer-v2/bundle
uv run --locked --offline python -m policyshift.reviewer --dataset artifacts/reviewer-v2/dataset --qa artifacts/reviewer-v2/qa verify --bundle artifacts/reviewer-v2/bundle
```

The bundle contains the task cards and authored outcomes, rubric, selected QA receipts and evidence, reference projections, evaluator scores, Q14 records, manifest and ZIP. The manifest lists every file’s size and hash and each selected task’s effective Q14 status. Verification reconstructs the bundle from the canonical dataset, current evaluator and checked QA receipts and compares it with the directory and unpacked archive. For a known distribution, pass `--expected-sha256` to `verify` with the ZIP digest from a trusted source. Apply the same optional global `--selection` argument to each command when using a custom selection with one complete triplet per family.

## Record an actual review

1. Open the task card and the rubric in the local draft. Review the task, authored outcome, scripted reference and verifier evidence. Preserve the prepared records as a snapshot.
2. In a copy of the records directory, edit the corresponding task JSON. Leave `binding` intact and replace the null `assessment` with the actual reviewer’s identifier, ISO 8601 timestamp with timezone, ratings, notes, critical-failure flag and decision.
3. Run `status --reviews <records-directory>` with the same dataset and QA arguments to check every record. Export with `--approved` only when each selected task has an accepted, current review and the automated gates pass. Use a fresh output directory for each snapshot.

The assessment fields are `reviewer_id`, `reviewed_at`, `ratings`, `notes`, `critical_failure` and `decision`. The seven rating keys are `correctness`, `ground_truth`, `verifier`, `realism`, `instruction_clarity`, `difficulty` and `metadata`. Each rating is an integer from 1 through 5. Reviewer decisions are `accepted`, `revision_required` or `rejected`. An acceptance requires 4/5 in each critical dimension, 80% weighted overall and `critical_failure` set to false.

A record with changed task, dataset, evaluator, rubric or reviewed evidence digests becomes stale. Keep the earlier record with its original evidence and prepare fresh records for the current evidence. Request a new review before accepting a changed task. Pending, stale, rejected and revision-required records block Q14-approved export. Draft export preserves those states.

Reviewer identity and notes are operator-supplied. The release checks their structure and digest bindings. The owner verifies reviewer identity and approval provenance separately. Keep the records and bundle local while review and distribution approval are pending. The README records Apache-2.0 as a proposal. The checked source tree has no adopted license file or declared package license.
