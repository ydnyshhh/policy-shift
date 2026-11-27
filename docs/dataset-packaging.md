# Dataset packaging

The offline registry compiles `document_governance/department_report` at its authored seed 42. It uses a local immutable fixture and makes no random draws. Generation requires a complete triplet and writes the variants in the same canonical order for every request. All three tasks belong to a single development split unit. Other seeds and scenarios are unsupported in M3.

## Identity and files

- The pair ID hashes the schema version, scenario, seed, and generator version. The task ID additionally hashes the complete variant specification. M1 and M2 task and pair IDs remain valid.
- `dataset_manifest.json` records lineage, task and pair counts, split membership, release QA and review states, and the exact byte SHA-256 and size of each payload. `SHA256SUMS` covers the payloads and dataset manifest. Both exclude their own digest from their preimage. JSON files end in a single LF. Canonical identity and oracle contract digests use the canonical JSON bytes without that terminator.
- `tasks.jsonl`, `pairs.jsonl` and per-task trusted manifests link the specifications, action and report-row schemas, expected outcomes, objective and event schedule. JSON references use pack-relative paths and optional `#/` fragments. Difficulty metadata records structural factors. Requested and empirical difficulty remain unset.
- No run IDs, wall-clock timestamps, host paths, source-control metadata, or episode traces enter the deterministic pack. Reference runs have unique IDs and a separate directory. A run originating from a pack records the dataset manifest digest.

## Separate views

| View | Files and use |
| --- | --- |
| `agent/` | Shared action schema and allowlisted initial observations. The three initial observations are byte-identical. Give agents only this subtree |
| `trusted/` | Full task specifications, manifests, evaluator contract, and report-row schema for the local runner and verifier |
| `reviewer/` | Local draft index and an allowlisted per-task projection of synthetic records, event summaries, and expected rows. The index records the digest and size of each selected file |

The dataset root and reviewer view contain trusted information. Standalone reviewer export requires `--draft`, writes only its selected files, and carries `review_pending` and `not_run`. The M3 draft contains no release receipts or reviewer approvals. Obtain separate permission before sharing it.

## Verification and relocation

`dataset verify` reproduces the canonical pack with the registered generator and compares its complete inventory and exact bytes. Relative path validation rejects traversal. The inventory rejects extra paths, symlinks and Windows junctions. The verifier reads only expected paths, even if a modified manifest claims a different inventory. It rejects hidden fields even when a modified pack supplies matching replacement checksums. Verification establishes conformance to the installed generator version and works with the pinned runtime on a copied directory. It assumes local files are stable during verification.

`run reference --dataset` uses the verified task specifications and writes a trusted run outside the pack. Each new episode saves its task specification beside its reference trace and final state. `replay --episode` can reconstruct and score the episode after copying that directory. It uses the installed evaluator and authored contract. The older `run evaluate` command still handles M1/M2 reference directories produced before the standalone episode format.
