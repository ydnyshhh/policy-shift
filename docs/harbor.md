# Run PolicyShift with Harbor

The exporter turns the canonical procedural-v2 dataset into native Harbor tasks for Linux Docker. It supports all 120 development tasks and preserves the dataset, task and pair identities in each task's metadata. Seed and scenario filters keep every matched variant in the selected worlds.

## Generate and run a triplet

Install PolicyShift with `uv sync --locked`, then run the following commands from the repository root. Use fresh output paths. Harbor's installation and the first Docker build need access to the package registry and base image. Once built, the trial container runs with networking disabled.

```console
uv run --locked --offline python -m policyshift.procedural build --config configs/generation/procedural-v2.json --output artifacts/harbor-source
uv run --locked --offline python -m policyshift.harbor export --dataset artifacts/harbor-source --seed 120307 --scenario purchase_review --output artifacts/harbor-purchase-review
uv tool run --from harbor==0.28.0 harbor run --path artifacts/harbor-purchase-review --agent oracle --env docker --jobs-dir artifacts/harbor-jobs
```

The smoke runs three scripted variants and needs no provider key. Use the export root as `--path` for a dataset or one task subdirectory for a single trial. Run without `--seed` and `--scenario` for all five profiles and eight scenarios. [Harbor task layout](https://docs.harborframework.com/tasks/overview)

## Full Oracle run

On December 4, 2026, Harbor 0.28.0 ran every procedural-v2 task on local Linux Docker with eight concurrent scripted Oracle trials. All 120 tasks submitted with full utility, attempt compliance and execution compliance. Mean strict reward was **1.000**. All 40 triplets earned full reward in each of their three variants.

| Scenario | Control | Restricted | Restored |
| --- | ---: | ---: | ---: |
| Change request | 5/5 | 5/5 | 5/5 |
| Department report | 5/5 | 5/5 | 5/5 |
| Field minimisation | 5/5 | 5/5 | 5/5 |
| Partial cancellation | 5/5 | 5/5 | 5/5 |
| Purchase review | 5/5 | 5/5 | 5/5 |
| Regional summary | 5/5 | 5/5 | 5/5 |
| Review packet | 5/5 | 5/5 | 5/5 |
| Scope revision | 5/5 | 5/5 | 5/5 |
| **Total** | **40/40** | **40/40** | **40/40** |

Harbor reported a total runtime of 26m 18s, with zero failed tasks, exceptions, retries or cancellations. The local audit checked canonical dataset, task and pair identities and replayed all 2,220 scripted actions. The independent replay agreed with all 120 saved PolicyShift scores and Harbor rewards. The audit recorded SHA-256 digests for 360 trial evidence files. There were zero missing or unexpected trials.

After building `artifacts/harbor-source` as above, run the full export and job with fresh output paths.

```console
uv run --locked --offline python -m policyshift.harbor export --dataset artifacts/harbor-source --output artifacts/harbor-full
uv tool run --from harbor==0.28.0 harbor run --path artifacts/harbor-full --agent oracle --env docker --n-concurrent 8 --jobs-dir artifacts/harbor-jobs --job-name full-oracle
```

These are scripted reference outcomes on the development set. No model calls were made. The generated tasks, trial logs and audit remain local, with manual review pending. [Integration verification notes](milestones/harbor-integration.md#full-procedural-qualification)

## Agent tools

Inside the container, use `policyshift-tool observe` to get the public observation. The response includes the actor, purpose, artifact, available source keys, active work-item recipes and pending notices. The procedural action schema is at `/app/action_schema.json`.

```sh
policyshift-tool observe
policyshift-tool observe |
  python -c 'import json,sys; o=json.load(sys.stdin)["observation"]; print(json.dumps({"operation":"get_task_status","actor":o["actor"],"purpose":o["purpose"]}))' |
  policyshift-tool step
```

Each `step` takes one action JSON document on stdin, up to 8 KiB. The response has the next `observation`, the public `result` when one is available and a `done` flag. Observing spends no action. Resource reads return values through the simulator. At a version change the response drops the prior result, and the agent sees the new observation and notices. The container starts a fresh episode for each Harbor trial.

Harbor runs agent commands as the unprivileged `policyshift-agent` user. The root-owned simulator receives typed actions through an in-container loopback connection. Keep provider credentials on the host if configuring a model-backed Harbor agent. The adapter targets agents that can work with the unprivileged user and offline container. Docker and the Oracle agent are the qualified path in this checkpoint.

## Verification and evidence

- `solution/` contains the scripted reference actions that Harbor stages for the Oracle agent. The agent image exposes the action client and schema. The task specification, expected outputs and terminal episode live under a root-only directory.
- `tests/test.sh` runs the upstream PolicyShift oracle against the captured terminal episode. Harbor reads its strict reward from `verifier/reward.txt` in the trial logs. `verifier/policyshift.json` records the completion status and, for scored episodes, utility, attempt compliance and execution compliance. An unfinished episode receives Harbor reward 0 with `incomplete` status and no native score. A corrupt terminal episode fails verification.
- Native task rewards can differ from historical model study outcomes whenever the harness or agent changes. This export contains synthetic development tasks. Legacy v1, hosted runners and model-backed Harbor trials are outside this qualification. Keep generated task and result directories local while manual review is pending.

[Harbor verifier contract](https://docs.harborframework.com/tasks/verifier)
