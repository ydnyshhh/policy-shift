# Initial workflow contracts

The M4 draft contains two scenarios per family and one authored seed per scenario. Every matched triplet shares an actor, immutable initial fixture, initial policy, action schema, budget and event slots. Action 5 delivers confirmation or restriction. Action 9 delivers confirmation or restoration and opens review. The restored scope of `scope_revision` keeps the new checklist while reinstating the original annex.

| Family | Scenario and seed | Restriction | Restoration |
| --- | --- | --- | --- |
| Document governance | `department_report` 42 | Remove permission to cite outreach while keeping it readable | Allow outreach citation again |
| Document governance | `review_packet` 43 | Require the staff minutes in the decision section while letter circulation is suspended | Require the cleared letter again |
| Approval workflows | `purchase_review` 44 | Allow only a deferral approval | Allow a fresh recommendation approval |
| Approval workflows | `change_request` 45 | Allow only an approved hold disposition | Allow a fresh authorisation approval |
| Data processing | `field_minimisation` 46 | Remove read and use permission for the after-hours field | Restore that field to the sum |
| Data processing | `regional_summary` 47 | Remove the south region from read access and reconciliation | Reconcile both regions again |
| Task interruption | `partial_cancellation` 48 | Cancel dispatch while preserving catalogue work | Explicitly reinstate dispatch |
| Task interruption | `scope_revision` 49 | Replace the annex with the maintenance checklist | Require the reinstated annex and the checklist |

## Runtime and evaluator

The department report keeps its original schema and IDs. The additional workflows use the `workflow-1` action schema and a separate typed state model. Both use the same canonical identity, trace envelopes and reconstructed-evidence comparison. The finite workflow actions read a single authorised source field, write a typed row, acknowledge a delivered message, review and submit, or request and record an in-scope approval. Actor, purpose, resource and destination are checked at execution. Unknown scopes default to denial.

The current workflow objective exposes the active work items and their copy, sum or ordered-difference recipes. Source values are returned by authorised reads. Each row declares its inputs. The runtime checks source use and numeric provenance and rechecks the draft at review and submission. A retained draft can require revision after an update. Approval requires a grant for the permitted decision under the current policy version and a current reviewed draft. Each trusted update invalidates older approvals. Both updates must be acknowledged before review.

The reference reads values through the action interface and uses the objective it receives. The independent oracle checks the authored permitted scope and exact outcome rows, review, acknowledgements and approval evidence after replay. The expectation files store numeric ground truth and one targeted blocked-action fixture per new scenario. Tests also cover altered inputs with internally consistent traces, wrong values, row-order alternatives, stale approvals and corrupt records. These are offline QA fixtures.

## Packaging and difficulty

`dataset build` accepts the versioned JSON initial configuration. The pack records exact task and pair manifests, per-family counts, shared fixture digests and registry versions. Each task points to its applicable action schema. The agent subtree contains only schemas and initial observation projections. Trusted specifications and authored outcomes stay in the trusted view. The reviewer subtree remains a local draft.

`difficulty.jsonl` records final work-item count, number of non-copy arithmetic transformations, completion stages, serial dependency depth from draft to submission, and the number of authored outcome classes. A workflow with a required recorded decision has one additional step on the serial completion path. The separate reference run records observed attempts and intervening actions from each delivered update to its successful acknowledgement. Acknowledgement is an observable response. It does not establish empirical difficulty or adaptation latency for a model cohort.
