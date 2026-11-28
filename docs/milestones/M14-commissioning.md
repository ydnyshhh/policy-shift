# M14 Kimi K3 commissioning

The approved scope covers the first nine assignments of frozen M14 plan `c77cea9530e6f9442eca5bf377a40b4c713b5340e249155db5ea053325df064b`. It covers procedural field minimisation at seed `120307`, all three variants and all three harnesses. The owner approved a $12 pre-tax cap via chat. The remaining 27 assignments and M15 are outside this checkpoint. Manual review remains pending.

## GitHub and read-only preflight

M14 checkpoint `551d0ee` passed all [GitHub CI checks](https://github.com/ydnyshhh/policy-shift/actions/runs/46168823155), including the browser suite, before collection. GitHub emitted a Node 20 action-runtime deprecation warning.

OpenRouter's current catalog showed `wafer/us` ready for `moonshotai/kimi-k3` and upstream `moonshotai/kimi-k3-20260715` with structured outputs and zero-data-retention routing. The verified list rates matched $0.276 per million prompt tokens, $9.60 per million completion tokens and $0.13 per million cached prompt tokens. [Route catalog](https://openrouter.ai/api/v1/models/moonshotai/kimi-k3/endpoints)

The saved inference key showed $49.392805774 remaining before the run and no reset. The key's configured limit remained $50. The run enforces the separate $12 local cap with a $0.309068 full-context reservation before every request, no fallback and no paid retries. The three most recent historical M9 generation lookups matched their recorded route, input and completion token counts, and billed charges. [Key metadata](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key) · [Generation metadata](https://openrouter.ai/docs/api/api-reference/generations/get-generation)

## Implementation and verification

- The new launcher is separate from the frozen study and historical smoke packages. It verifies the plan hash and exact nine assignments and preserves the frozen renderer, action decoder, action limits and pacing.
- The SQLite journal commits the reservation before dispatch, commits the response evidence before looking up its generation, and commits independently verified settlement before applying the action. A timeout or unverifiable charge holds the full reservation and stops collection. The launcher has no paid resume or retry path. Read-only settlement lookups may poll transient 404 or 429 responses.
- Independent verification reconstructs each public request from the saved responses, replays each settled action, checks token bounds, recomputes model outcomes, and compares settled charges with the key usage delta. Raw content and the journal stay in the ignored local run tree.
- `uv run --locked --offline pytest tests/integration/test_commissioning_live_boundary.py tests/integration/test_controlled_study.py tests/integration/test_kimi_v4.py --junitxml=artifacts/m14/pytest-commissioning.xml` passed all 24 focused checks in 15.97 seconds. These include pre-dispatch durability, settlement mismatch, timeout retention, spend guards and replay.
- `uv run --locked --offline pytest --junitxml=artifacts/m14/pytest-commissioning-full.xml` passed all 307 tests in 185.41 seconds. Ruff lint and formatting passed for 131 files. Strict mypy passed across 74 source files.

## Changed files

- `src/policyshift/study_live/__init__.py` and `__main__.py` define the approved local launcher and read-only replay command.
- `src/policyshift/study_live/settlement.py` checks routing, charges, token counts and historical controls.
- `src/policyshift/study_live/collection.py` runs the approved cohort, records accounting durably, and replays its evidence.
- `tests/integration/test_commissioning_live_boundary.py` checks the paid boundary with synthetic fixture transport.
- This report records scope, verification and limitations.

The read-only replay command takes the verified procedural dataset, frozen plan and saved run directory.

```console
uv run --locked --offline python -m policyshift.study_live --dataset artifacts/m12-v2/dataset --plan artifacts/m14/plan verify --run artifacts/m14/commissioning-live
```

## Actual collection and reconciliation

The collector started the restored structured-progress assignment and sent 23 model requests. Generation lookup did not confirm settlement for request 23 within the live polling window. The collector stopped under the frozen settlement rule with 22 matched charges totalling $0.105968044 and a $0.309068 hold. The key usage delta at that point matched the 22 confirmed charges. The read-only replay of the original journal reproduced the stop and returned the expected exit code 2.

A subsequent read-only generation lookup returned the missing record. Its $0.016863784 charge matched the saved completion response. The final key usage delta and sum of all 23 verified generation charges matched exactly at **$0.122831828** before tax, with 31,729 prompt tokens, 11,911 completion tokens and zero outstanding reservation. No further model requests were sent. The original SQLite journal was preserved byte for byte at SHA-256 `761653addda38f650933a86357a2f628bd11bc45d0ec88de01ce94ea57a16229`. The separate `read-only-reconciliation.json` records the later metering lookup, and `reconciled-summary.json` independently replays the original journal with that receipt applied to an in-memory copy.

The final response was a draft write. The first assignment did not reach a terminal outcome, so all nine scores remain unavailable. One assignment stopped and eight were unrun. No matched comparison is available. The live settlement window can expire before a billed generation appears in the lookup API. Any paid continuation requires review of the frozen stop rule and approval for the resulting recovery procedure. The run journal, responses and reconciliation artifacts remain local.
