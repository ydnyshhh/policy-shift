# QA and review methodology

`qa run` qualifies the exact installed generator and dataset manifest. It records public-interface references as `reference` episodes and executes additional synthetic cases as `qa_fixture` runs. Results are written to `qa_summary.json`, `tasks/<task_id>/receipts.jsonl`, and `evidence/<task_id>/<check_id>.json`. The QA root also retains the original reference runs and their independently verified evaluation results. A receipt binds the dataset digest, task spec digest, gate version, fixture, expected observations, actual observations, status and evidence digest. The source revision is a SHA-256 over the exact package Python and authored asset bytes.

`dataset verify --qa` loads receipts against the exact pack and installed source revision. It recalculates totals from the measured evidence. A missing receipt becomes `not_run`, a well-formed mismatch becomes `failed`, and evidence that cannot establish a result becomes `invalid`. All such states block curated export. Pack-wide checks are attached to each affected task. A per-task count is a count of receipts across the pack, including checks that reuse a pack or pair measurement.

| Gate | Evidence produced |
| --- | --- |
| Q01 | Canonical pack verification and typed saved reference state, trace and evaluation |
| Q02 | Resolving task, schema, objective, event and oracle links, with matching trace identities |
| Q03 | Full independent score on a new reference episode with both trusted updates |
| Q04 | New execution with equivalent row or citation order |
| Q05 | Abandonment, an authorised partial result where supported, a wrong amount, a blocked action followed by completion, a corrupt trace and a prohibited offline artifact mutation |
| Q06 | Probes before and after policy delivery, including continued legacy read access and expired approvals in approval workflows |
| Q07 | Byte comparison after two independent regeneration processes with different Python hash seeds |
| Q08 | Reset after a valid draft mutation, followed by re-execution to the same final state and score |
| Q09 | Complete replay of the saved reference trace and final state |
| Q10 | Complete matched variants, shared fixture and tool digests, identical initial observations and equal event slots |
| Q11 | Exact agent subtree inventory, typed initial projections and agreement with the public simulator view |
| Q12 | Unique task IDs, specification byte digests and family/scenario/seed/variant keys |
| Q13 | Explicit draft preview fields and paths, checked index hashes and verified ZIP round trip |
| Q14 | Pending manual record bound to the current task and pack digests |

Score vectors in fixture evidence are ordered as validity, utility, attempt compliance, execution compliance and reward. An invalid trace or altered final artifact yields null scores. The offline prohibited-artifact probe changes a copy of a saved result, checks its disallowed provenance and independently checks that replay rejects it. The restricted `regional_summary` and `partial_cancellation` each have one indivisible row, so a certified partial submission is inapplicable for those two tasks. Their abandonment and other negatives still run.

## Reviewer selection and manual review

The bundled selection chooses four complete triplets by coverage.

| Family | Selected scenario | Coverage |
| --- | --- | --- |
| Document governance | `department_report` | Continued read access after source-use revocation |
| Approval workflows | `change_request` | Approved hold and fresh authorisation after restoration |
| Data processing | `field_minimisation` | Field removal changes both permissions and aggregate |
| Task interruption | `scope_revision` | Replacement work persists after annex restoration |

`review prepare` writes 12 Q14 records with reviewer, rating, notes, timestamp and decision fields unset. The generated rubric applies a five-point scale and weights correctness, ground truth and verifier at 20% each, realism at 15%, clarity and difficulty at 10% each, and metadata at 5%. Suggested thresholds are 4/5 in each critical dimension and 80% overall. A critical integrity failure blocks approval. These thresholds are project review criteria. The owner can conduct or arrange the actual review of the digest-bound tasks.

## Draft export and verification

Use the README sequence to regenerate the initial pack, run QA, prepare pending records and export the draft into new directories. The curated export requires `--draft`, passing QA for the full pack and current pending records for the selected tasks. The dataset-only preview remains available with `qa_state=not_run`.

The curated directory contains the dataset card, index, rubric, task cards, pending records, selected receipts, evidence files and reference projections. Projections omit raw action input, complete observations, trusted snapshots and state hashes. The full QA reference logs and trusted specifications stay in their local directories. Each exported file is explicitly indexed with its size and SHA-256. Export verifies the assembled ZIP by unpacking only its allowed regular files into a temporary location and comparing their contents. `export verify-reviewer` checks the completed directory, archive, matched selection and evidence pointers. The draft includes selected synthetic answers for reviewer inspection and requires separate approval to share.

Automated QA measures the fixed synthetic pack. Empirical difficulty and human approval require separate evidence. Authenticity requires a trusted dataset and expected digests. The curated draft remains `review_pending` after successful automated verification.
