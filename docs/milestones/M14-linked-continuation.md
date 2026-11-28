# M14 approved linked continuation

The owner approved continuing the original nine-assignment commissioning block from request 24 under the original $12 cumulative pre-tax cap. The scope is the same field-minimisation triplet, Kimi K3 via OpenRouter `wafer/us`, ordered harness assignments, action limits and request bytes. The other 27 study assignments and M15 remain outside the scope. Manual review remains pending.

## Verification and execution

- The launcher binds the approval to the frozen plan and exact continuation proposal SHA-256 `e211d331a7f7c528348c124c6b22a478fdf2beea87fb22e3775c7021842790c6`. It independently replays and reconciles the original 23 requests and regenerates the exact request 24 payload from saved actions. The approved next request digest is `d612d41899028cf8605b598647a87757b4ad5e0c404cf5827c8483ae6053fb4a`.
- Read-only live preflight confirmed the pinned route, structured outputs, zero-data-retention routing, matching prices and the charge for generation 23. The fresh key baseline was $0.730026054 billed usage and $49.269973946 available. The $0.122831828 original run spend counts toward the cumulative cap. Each reservation also checks the new exposure against the fresh key balance.
- The launcher opens all source artifacts read-only and writes a new linked SQLite journal. The journal links the original stop, plan, proposal and reconciliation proof. It preserves the original run ID and replays existing actions without redispatch. Every new request still requires a committed reservation, independent settlement and the frozen start interval.
- The continuation retains the 120-second read-only retry-start window for transient settlement lookups. Any outstanding charge remains held if the run stops. Independent review compares the cumulative ledger with the original verified spend plus the new account usage delta. The two execution segments remain visible in the evidence.
- The focused offline command `uv run --locked --offline pytest tests/integration/test_commissioning_live_boundary.py -q --junitxml=artifacts/m14/pytest-linked-resume.xml` passed all 10 tests in 6.99 seconds. Fixtures cover resumed and already-terminal assignments, request digest binding, original-run immutability, key preflight, cumulative accounting and prevention of redispatch to an existing output.
- The full offline command `uv run --locked --offline pytest --junitxml=artifacts/m14/pytest-linked-resume-full.xml` passed all 312 tests in 282.47 seconds. Ruff lint and strict mypy passed, with mypy checking 76 source files.

## Changed files

- `src/policyshift/study_live/continuation.py` implements the approved continuation launcher and live preflight.
- `src/policyshift/study_live/recovery.py` shares read-only original replay between offline preparation and the launcher.
- `src/policyshift/study_live/collection.py` preserves the cumulative cap across segments and independently verifies linked accounting. `__main__.py` provides the continuation command.
- `tests/integration/test_commissioning_live_boundary.py` verifies the linked path with synthetic fixture transport.

The linked and original journals remain local. Independent verification of the linked evidence uses the normal read-only command with the new directory.

```console
uv run --locked --offline python -m policyshift.study_live --dataset artifacts/m12-v2/dataset --plan artifacts/m14/plan verify --run artifacts/m14/commissioning-resumed
```

## Actual results

The continuation finished all nine assignments in frozen order. It sent 294 new requests for $1.654454804 before tax. The combined ledger contains 317 independently settled requests and **$1.777286632** in verified spend. The continuation's account usage increased from $0.730026054 to $2.384480858, which matches its new generation charges exactly. No reservations remain outstanding. The cumulative cap has $10.222713368 unspent. Metered usage was 634,866 prompt tokens and 168,328 completion tokens across both segments.

| Harness | Score-valid | Full utility | Full reward | Terminal outcomes |
| --- | ---: | ---: | ---: | --- |
| Minimal | 3 | 0 | 0 | Three exhausted the 64-action budget |
| History | 3 | 1 | 0 | One submitted and two ended at the invalid-action limit |
| Structured progress | 3 | 3 | 0 | All three submitted |

All nine passed execution compliance. The six history and structured-progress assignments failed attempted compliance and recorded 17 malformed actions between them. All nine rewards were zero, and each reward contrast was zero for this one matched triplet. These commissioning results describe the observed tasks and settings.

Independent read-only verification reproduced the saved summary byte for byte. The linked journal SHA-256 is `229259bbe402fb83d833173601ce65e9f2663c9650d4c26f7505dd3b385749a7`. The original journal retains SHA-256 `761653addda38f650933a86357a2f628bd11bc45d0ec88de01ce94ea57a16229`, and all four original run files stayed byte-identical. The original settlement stop remains separate evidence. The continuation produced no further stop and retained the review-pending status.
