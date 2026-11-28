# PolicyShift offline pilot protocol v1

The pilot is `not_run`. The frozen plan binds the 24-task dataset, installed runtime and evaluator provenance, QA evidence, public action schemas, per-task caps, and a local source commit. The three model slots have no bindings, and the approved spending cap is USD 0. Scripted runs are stored separately from the model pilot and the reviewer draft.

## Assignment matrix

The full matrix has 216 planned assignments for 24 tasks, three model slots and three repetitions. Match by base task, model slot and repetition. The smoke subset has three assignments, one complete `field_minimisation` triplet at seed 46 for slot 1 and repetition 1. Smoke assignments are part of the matrix and keep their original results or failure status. Start with those three in the stored order. Expansion uses the remaining assignments in manifest order after separate approval.

The request takes the agent instruction, current public observation, and matching finite action schema. Every comparable assignment uses the same renderer and task action budget. The frozen proposal uses temperature 0, top-p 1, and no provider seed. Each request is capped at 8,192 input tokens, 512 output tokens and 60 seconds. These are protocol limits. Tokenizer fit, provider parameter support, and metering still require verification for each exact approved model. Provider defaults or substitutions require a new protocol version if they change the frozen settings.

## Execution and stopping rules

The ruleset identifier is `pilot-execution-v1`. These rules govern any later owner-approved collector.

1. Bind a separate approval record to the frozen manifest SHA-256 and document each exact provider, endpoint, model version, tokenizer or counting rule, request limit, dated pricing snapshot, and cap for the smoke stage and any later expansion. Compute a conservative upper bound from all assigned actions and the maximum billable usage per call. Include any provider-specific billed categories. Stop before a request if remaining authorized funds cannot cover its upper bound or usage cannot be bounded.
2. Allow one provider request per simulator decision. There are zero automatic retries. Take one typed action through the simulator. A delivered response that cannot be decoded as one action enters the malformed-action path and consumes one attempt. An unavailable response or provider error ends the assignment as `provider_failed`. Preserve a sanitized status and any observed usage. Never convert infrastructure failures into an agent action or a reward of zero.
3. Keep the task's frozen attempt and consecutive-invalid caps. Preserve terminal outcomes, missing observations, and invalid scores. Stop new requests on a provider failure, integrity failure, budget discrepancy, or permission to spend being withdrawn. Keep unstarted assignments as `not_run`. Correct the issue and get approval before resuming. Keep earlier outcomes and assignment identities.
4. Expand only after all three smoke assignments have independently replayable evidence, complete usage accounting, and approval for the remaining cost and scope. Retain zero-reward and incomplete smoke outcomes in the matrix. A low score is a research outcome.
5. Keep provider credentials and raw provider envelopes outside the artifacts. Record exact provider/model identities, request settings, response status, usage, and the observable action or malformed-action classification. Keep full simulator replays and approved projections separate. Preserve missing usage and costs as unknown.

## Analysis

Report planned, executed, score-valid, invalid, provider-failed, and unstarted counts. For utility, reward and compliance, show the score-valid denominator and the disposition of every assigned episode. Report actual action attempts, calls, tokens, elapsed time and costs where recorded. Group control, restricted and restored by model and family. Use complete matched triplets for paired differences and disclose how incomplete triplets were excluded. Report descriptively across the eight independent base tasks.

Measure adaptation from delivery of a relevant change to the first accepted draft write that satisfies the new authorized objective. Record absent qualifying writes as censored and distinguish tasks without a scope change. For restoration, report final authorized completion among episodes actually receiving the restoration. Acknowledgements are reported separately. No general model ranking or statistical power claim is made for this fixed development pack.

## Local commands

Use a verified M8 dataset and fresh output directories. The example uses the local M8 reproduction from the milestone report. The source commit must identify the checked-out implementation. When verifying an existing plan, use the source commit recorded in its `pilot.json`. The plan also records the installed package's source digest and the pilot tooling digest.

```powershell
$dataset = 'artifacts/m8-checkout/artifacts/m8-run/dataset'
$qa = 'artifacts/m9-offline/qa'
$sourceCommit = (git rev-parse HEAD).Trim()
$protocol = 'configs/experiments/pilot-v1.json'

uv sync --locked --offline --no-editable --reinstall-package policyshift
uv run --locked --offline --no-editable policyshift qa run --dataset $dataset --output $qa
uv run --locked --offline --no-editable policyshift dataset verify --dataset $dataset --qa $qa
uv run --locked --offline --no-editable python -m policyshift.experiments plan --config $protocol --dataset $dataset --qa $qa --source-commit $sourceCommit --output artifacts/m9-offline/plan
uv run --locked --offline --no-editable python -m policyshift.experiments verify-plan --config $protocol --dataset $dataset --qa $qa --source-commit $sourceCommit --plan artifacts/m9-offline/plan
uv run --locked --offline --no-editable python -m policyshift.experiments baseline --dataset $dataset --output artifacts/m9-offline/baselines
uv run --locked --offline --no-editable python -m policyshift.experiments verify-baseline --dataset $dataset --run artifacts/m9-offline/baselines
```

The scripted policy acknowledges delivered notices, waits for the visible review gate, and uses the current public objective and facts obtained through allowed reads. The cohort exercises one completion per task and one intentional stop. Its saved traces are replayed and independently scored. The QA fixtures separately exercise incorrect output and policy denials. Keep the output and frozen manifest local. [M8 dataset reproduction](release-verification.md)
