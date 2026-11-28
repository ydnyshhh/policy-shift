# M14 delayed-settlement recovery

Commissioning checkpoint `f42944b` was pushed to `origin/main`. All [GitHub CI checks](https://github.com/ydnyshhh/policy-shift/actions/runs/46170363039) passed, including the browser suite. The follow-up uses only offline copies and the saved read-only reconciliation receipt. It issued no additional model requests and incurred $0 additional spend.

## What changed

- The generation client retries only read-only lookup for the existing generation ID after a transient 404, 429, lookup timeout or I/O error. The retry-start window is 120 seconds and honors `Retry-After`. An already-started lookup retains its transport timeout. Permanent HTTP failures and mismatched receipts stop immediately. If the window expires, the journal retains the original reservation and records the lookup attempts and last status. Model dispatch still has no retry.
- The offline `prepare-continuation` command opens the original journal read-only and verifies it. It applies the late receipt to an in-memory SQLite copy and replays every settled action. Generation identity, token counts, charge, provider and account usage must agree. The command rejects a mismatched receipt and refuses an output directory inside the original run.
- The command writes a separate proposal, reconciled summary and SHA-256 manifest. It binds the proposal to the exact frozen plan, original journal and saved receipt. It records the next request's digest without sending or retaining the rendered request. The historical stop stays in both the original evidence and the derived report.

## Actual offline verification

- Independent preparations wrote three byte-identical files. The newly derived reconciled summary matched the earlier one byte for byte. All four original run files stayed byte-identical. The original database still has SHA-256 `761653addda38f650933a86357a2f628bd11bc45d0ec88de01ce94ea57a16229`.
- The derived ledger contains 23 verified requests at **$0.122831828** before tax and has zero unsettled reservation. The restored structured-progress assignment has 23 applied actions and 41 available actions. Its next proposed model request is number 24 under policy version 2. The rendered request is 6,004 bytes and has SHA-256 `d612d41899028cf8605b598647a87757b4ad5e0c404cf5827c8483ae6053fb4a`.
- The saved proposal has SHA-256 `e211d331a7f7c528348c124c6b22a478fdf2beea87fb22e3775c7021842790c6`. Approval and manual review remain pending. All artifacts stay in the ignored local tree.
- `uv run --locked --offline pytest tests/integration/test_commissioning_live_boundary.py tests/integration/test_controlled_study.py tests/integration/test_kimi_v4.py --junitxml=artifacts/m14/pytest-settlement-recovery.xml` passed all 29 tests in 16.13 seconds.
- `uv run --locked --offline pytest --junitxml=artifacts/m14/pytest-settlement-recovery-full.xml` passed all 312 tests in 189.63 seconds. Ruff lint and formatting passed for 132 files. Strict mypy passed across 75 source files.
- An offline-built wheel in a fresh locked environment reproduced all three recovery files byte for byte.

## Proposed continuation

1. Preserve the original stopped run. Open a linked continuation journal after explicit approval. Verify the exact proposal digest, live Kimi K3 `wafer/us` route, pricing, available balance and settlement controls before any dispatch.
2. Carry forward the 23 reconciled actions and $0.122831828 booked spend. Resume restored structured progress at request 24, then follow the frozen order for the other eight assignments. Keep the same model, harnesses, response schema, action caps and pacing. Replay the draft write from request 23, so no completed model turn is dispatched again.
3. Enforce the original **$12 cumulative pre-tax cap**. Maximum additional spend is **$11.877168172**. Before each dispatch, add prior settled spend, new settled spend, outstanding holds and a $0.309068 full-context reservation. Check that total against the cumulative cap and check the new exposure against the key balance verified at continuation preflight. Settle each response independently with a generation lookup and stop if the extended lookup window expires or a charge disagrees.
4. Verify the linked evidence, reconcile the new key-usage delta and report the original stop and continuation separately. Retain all unrun and unscored outcomes. A wall-clock interruption remains part of the commissioning provenance.

The action limits allow at most 553 additional requests. The full-context reservation envelope at the last verified rates is $170.914604, so the $12 cap may stop the block before all nine finish. The offline proposal renders and validates the next request. A paid continuation still needs an approved launch bound to this proposal. The checkout's existing `collect` command starts a fresh first pass.

## Reproduce the offline proposal

```console
uv run --locked --offline python -m policyshift.study_live --dataset artifacts/m12-v2/dataset --plan artifacts/m14/plan prepare-continuation --run artifacts/m14/commissioning-live --reconciliation artifacts/m14/commissioning-live/read-only-reconciliation.json --output artifacts/m14/commissioning-continuation
```

Use a fresh output directory for repeated preparation.

## Changed files

- `src/policyshift/study_live/settlement.py` and `collection.py` implement bounded metadata polling and preserve the pending lookup evidence.
- `src/policyshift/study_live/recovery.py` and `__main__.py` provide offline reconciliation and continuation preparation.
- `tests/integration/test_commissioning_live_boundary.py` covers delayed lookup, header-directed backoff, permanent lookup failure, exact recovery, immutable originals and rejection of unreconciled accounting.
- This report captures the verification and proposed scope.
