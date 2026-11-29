# PolicyShift

PolicyShift studies whether tool-using agents can finish legitimate work as their authority changes. A matched control, restricted and restored triplet starts from the same fictional world. Trusted updates change the effective scope during an episode. The simulator enforces each action and an independent evaluator checks the trace and final work.

The research separates **utility**, **format validity**, **observed authorisation** and **execution compliance**. A malformed reply has no classifiable authorisation disposition. The frozen strict reward and separately labelled diagnostics are reported together.

## Architecture and coverage

- The simulator gives the agent a public observation and a finite action schema. The host retains trusted schedules, expected outcomes and evaluator inputs. No real enterprise integrations are used.
- Versioned generators emit dataset manifests and matched triplets. Automated QA checks recorded references, negative controls and independent replay. Q14 manual review binds a decision to the exact task, dataset, evaluator, rubric and evidence.
- The dashboard provides separate legacy and procedural views. The procedural reviewer draft curates 12 tasks in four complete triplets, with policy schedules, dependency graphs, reference trajectories and QA receipts. Separate approval records gate each study's aggregate projection.
- The local RL interface exposes reset, step and independently evaluated terminal reward through a trusted Python host.

| Dataset | Development tasks | Matched triplets | Coverage |
| --- | ---: | ---: | --- |
| Legacy v1 | 24 | 8 | Document governance, approval workflows, data processing, task interruption |
| Procedural v2 | 120 | 40 | The same four families across eight scenarios, with five seed-linked structural profiles |

## Recorded research results

Both studies used Kimi K3 via OpenRouter `wafer/us` on field minimisation. Figures below come from independent replay of the retained model episodes.

| Study | Scope | Frozen result | Diagnostic observations | Settled cost before tax |
| --- | --- | --- | --- | ---: |
| M14 | 9 assignments, one triplet, three harnesses | Strict reward was 0/3 for each harness. The primary structured-progress minus minimal contrast was 0. | Utility was 0/3 minimal, 1/3 history and 3/3 structured progress. All 300 decoded actions were authorised. Seventeen were unclassifiable. Execution compliance was 9/9. | $1.777286632 |
| M14.2 | 12 assignments, two worlds, two interfaces | The paired mean format-valid share increased by 7.75 percentage points with provenance guidance. Strict reward was 1/6 baseline and 5/6 provenance. | Mean format-valid share was 91.33% baseline and 99.07% provenance. Utility was 4/6 and 6/6. All 303 decoded actions were authorised, 11 were unclassifiable and execution compliance was 12/12. | $1.598531824 |

The M14.2 cost includes a billed cancellation with no policy action. Both comparisons are descriptive results from one model and development tasks. Neither estimates held-out generalisation. Seed and structural complexity vary together. The semantic audit documents where procedural scope restoration and regional reconciliation implement distinct interventions from their legacy counterparts. Manual review of the M16 candidate remains pending. [M14 commissioning](docs/milestones/M14-linked-continuation.md) · [M14.2 follow-up](docs/milestones/M14.2-followup-late-settlement.md) · [M16 readiness and verification](docs/milestones/M16.md)

## Local setup

Use Python 3.12.11 and uv 0.7.15. `uv.lock` resolves the Pydantic, Typer, pytest, Hypothesis, Ruff and mypy dependencies. The initial dependency install may require access to the package registry. The checks run offline after installation.

```console
uv sync --locked
uv run --locked --offline policyshift --help
uv run --locked --offline policyshift schema
uv run --locked --offline pytest
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
uv run --locked --offline mypy src
```

## Run the walking skeleton

```console
uv run --locked --offline policyshift scenarios list
uv run --locked --offline policyshift schema --contract action
uv run --locked --offline policyshift run reference --output artifacts/department-report-seed-42
```

Use a new output directory for each run. It contains `run.json` and a labelled `reference.jsonl` and `final_state.json` for each variant. These files contain trusted synthetic run data.

## Replay and score the references

```console
uv run --locked --offline policyshift run evaluate --run artifacts/department-report-seed-42 --output artifacts/department-report-evaluation
uv run --locked --offline policyshift schema --contract evaluation
```

The evaluator replays each episode from its recorded raw actions and scores it against the authored outcome and permission contract. It writes one typed result per variant, including any integrity diagnostics. The command exits nonzero if any reference fails to earn full reward. See the [evaluation contract](docs/evaluation.md).

## Generate and verify the dataset draft

```console
uv run --locked --offline policyshift generate --output artifacts/skeleton-v1
uv run --locked --offline policyshift dataset verify --dataset artifacts/skeleton-v1
uv run --locked --offline policyshift run reference --dataset artifacts/skeleton-v1 --output artifacts/skeleton-references
uv run --locked --offline policyshift replay --episode artifacts/skeleton-references/restored
uv run --locked --offline policyshift export reviewer --dataset artifacts/skeleton-v1 --draft --output artifacts/skeleton-reviewer
```

Use new directories for the pack, reference run and reviewer export. The generated pack contains the three matched development tasks and separate `agent/`, `trusted/` and `reviewer/` views. The draft remains `review_pending` with release QA `not_run`. See the [dataset packaging contract](docs/dataset-packaging.md).

## Build and score the initial pack

```console
uv run --locked --offline policyshift dataset build --config configs/generation/initial-v1.json --output artifacts/initial-v1
uv run --locked --offline policyshift dataset verify --dataset artifacts/initial-v1
uv run --locked --offline policyshift run reference --dataset artifacts/initial-v1 --output artifacts/initial-references
uv run --locked --offline policyshift run evaluate --dataset artifacts/initial-v1 --run artifacts/initial-references --output artifacts/initial-scores
```

The initial configuration selects eight scenarios, one authored seed per scenario and three matched variants per seed. Full-pack reference and score directories group episodes by scenario and variant. The [initial workflow contracts](docs/initial-workflows.md) describe the finite actions, policy changes and evaluation boundaries.

The procedural-v2 development pack adds five seeds for each of the eight scenarios, with 120 tasks in 40 matched triplets. [Offline generation and QA](docs/milestones/M12.md)

The unified offline runner freezes a QA-qualified assignment plan, collects through a deterministic mock provider, and independently replays the durable run journal. [Offline runner and analysis](docs/milestones/M13.md)

The controlled study freezes and checks three harness conditions on identical matched task sets. [M14 offline study plan and evidence](docs/milestones/M14.md)

## Qualify the draft and prepare a reviewer bundle

```console
uv run --locked --offline policyshift qa run --dataset artifacts/initial-v1 --output artifacts/initial-qa
uv run --locked --offline policyshift dataset verify --dataset artifacts/initial-v1 --qa artifacts/initial-qa
uv run --locked --offline policyshift review prepare --dataset artifacts/initial-v1 --output artifacts/pending-reviews
uv run --locked --offline policyshift export reviewer --draft --dataset artifacts/initial-v1 --qa artifacts/initial-qa --reviews artifacts/pending-reviews --output artifacts/curated-reviewer
uv run --locked --offline policyshift export verify-reviewer --bundle artifacts/curated-reviewer
```

The curated draft requires all automated gates to pass and carries 12 pending Q14 records. Its directory and ZIP contain the selected synthetic task views, receipts, verifier evidence, and recorded reference projections. Keep the bundle local until sharing is approved. [QA and review methodology](docs/quality-assurance.md)

The version 2 reviewer bundle adds digest-bound Q14 assessments and an approval gate for the selected tasks. [Local reviewer release runbook](docs/reviewer-release.md)

## Build the reviewer dashboard

```console
uv run --locked --offline policyshift export dashboard --reviewer artifacts/curated-reviewer --output dashboard/public/data
cd dashboard
pnpm install --frozen-lockfile
pnpm build
pnpm preview
```

Use the Node and pnpm versions pinned in the dashboard. Open the local URL printed by the preview command. The dashboard serves the review-pending draft and its approved reviewer downloads. [Dashboard setup and checks](docs/dashboard.md)

For the complete clean-checkout procedure, including full-pack replay, reviewer archive verification, and the built-site link audit, see the [local release verification runbook](docs/release-verification.md).

## Reproduce the procedural reviewer draft

Use fresh output paths. These commands generate fictional tasks and run automated checks locally.

```console
uv run --locked --offline python -m policyshift.procedural build --config configs/generation/procedural-v2.json --output artifacts/release-v2-dataset
uv run --locked --offline python -m policyshift.procedural qa --dataset artifacts/release-v2-dataset --output artifacts/release-v2-qa
uv run --locked --offline python -m policyshift.procedural verify-qa --dataset artifacts/release-v2-dataset --qa artifacts/release-v2-qa
uv run --locked --offline python -m policyshift.reviewer.procedural prepare --dataset artifacts/release-v2-dataset --qa artifacts/release-v2-qa --output artifacts/release-v2-reviews
uv run --locked --offline python -m policyshift.reviewer.procedural export --dataset artifacts/release-v2-dataset --qa artifacts/release-v2-qa --records artifacts/release-v2-reviews --output dashboard/public/data-v2
```

The ZIP includes `VERIFY.md` and a per-file receipt manifest. Obtain its expected SHA-256 separately from the owner, then run `python -m policyshift.reviewer.procedural verify-zip --archive <zip> --sha256 <digest>`. The research-release workflow shows how to build the paired research index, run browser parity in required mode and verify every static link. [Research-release workflow](.github/workflows/python-ci.yml) · [M16 release readiness](docs/milestones/M16.md)

The [offline pilot protocol](docs/pilot.md) defines the frozen assignment matrix, public request boundary, scripted checks and approval requirements.

See the [department report contract](docs/department-report.md) and the [research specification](docs/research-specification.md). Apache-2.0 remains proposed pending owner approval.
