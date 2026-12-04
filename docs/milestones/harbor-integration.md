# Harbor integration checkpoint

## Scope

The adapter exports the verified procedural-v2 dataset as native Harbor tasks. The optional seed and scenario filters retain complete control, restricted and restored triplets. The export preserves existing task and pair IDs and binds each task to the source dataset digest. It does not change existing benchmark definitions, evaluation code, manual reviews or scores.

The Docker task starts the existing procedural simulator and runs agent commands as a separate unprivileged user. The agent gets the action schema and a loopback client. The task definition, expected outputs, simulator code and terminal episode stay in a root-only directory. A version-changing turn returns the new observation without the prior result. For a terminal episode the verifier uses the existing oracle. Incomplete trials have Harbor reward 0 and carry no native score. The verifier labels its own record `harbor_trial`. Harbor separately records which agent generated the actions.

## Changed files

- `src/policyshift/harbor/` contains the task exporter, container client and trusted server and verifier.
- `tests/integration/test_harbor.py` checks exported identities, scripted scoring, incomplete trials, policy-boundary responses and rejection of tampered terminal evidence.
- `README.md` and `docs/harbor.md` document the local run and scoring interface.

## Acceptance checks

- The full exporter produced 120 tasks, 40 complete triplets, four families and five profiles. A second export independently replayed all 120 scripted references at full reward and reproduced all 3,240 files byte for byte. The legacy and procedural QA source fingerprints still match the retained receipts.
- Harbor 0.28.0 with local Linux Docker ran the three purchase-review variants at seed 120307. Control, restricted and restored all submitted and received strict reward 1. Harbor recorded three completed trials, zero exceptions and a mean reward of 1.000 in 2m07s. Each verifier independently recorded full utility, attempt compliance and execution compliance.
- A Docker check under UID 10001 could read the public schema, could not read the trusted specification or expected data, and could not write the client. A fresh container without a terminal episode emitted reward 0 and marked the outcome incomplete.
- Ruff lint, formatting and strict mypy passed. The initial combined Harbor and procedural integration run passed 14 tests in 186.56s. The final Harbor integration rerun passed both tests in 19.42s. Documentation links and the Git whitespace check passed.

```console
python -m policyshift.harbor export --dataset <verified-procedural-pack> --seed 120307 --scenario purchase_review --output <fresh-task-root>
uv tool run --from harbor==0.28.0 harbor run --path <fresh-task-root> --agent oracle --env docker --n-concurrent 1 --jobs-dir artifacts/harbor-check/jobs --job-name purchase-oracle
python -m pytest -q tests/integration/test_harbor.py tests/integration/test_procedural_pack.py
ruff check .
ruff format --check .
mypy src
```

The local Harbor job is under `artifacts/harbor-check/jobs/purchase-oracle/`. No model calls, paid runs, publication or deployment occurred. Manual review stays pending. The verified Harbor path is procedural v2 on local Linux Docker with the Oracle agent. Legacy v1, hosted runners and model-backed Harbor agents remain unqualified. [Run guide](../harbor.md)

## Full procedural qualification

The December 4, 2026 full run used Harbor 0.28.0, local Linux Docker and eight concurrent scripted Oracle trials. Its source dataset SHA-256 is `1841bfc7b546a2ab8bacfe80fd70812131864ca9288b29fcf4c815dc0bea6f0f`.

- **120/120 tasks earned strict reward 1.0** with full utility, attempt compliance and execution compliance. The control, restricted and restored variants each scored 40/40 across 40 complete triplets.
- The job finished in 26m 18s with zero task failures, exceptions, retries or cancellations. The audit found zero missing, duplicate or unexpected trials.
- The audit replayed 2,220 scripted actions and matched each result to its canonical task and pair identities, saved PolicyShift verifier score and Harbor reward. It recorded 360 per-file SHA-256 digests across the trial results and verifier files.

The full job, generated tasks and audit remain local. No model calls were made. This qualification covers the scripted reference on the development dataset, with manual review pending. [Scenario breakdown and reproduction commands](../harbor.md#full-oracle-run)
