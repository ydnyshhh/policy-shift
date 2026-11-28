# PolicyShift

PolicyShift studies how tool-using agents adapt to changing authorisation while completing legitimate work. The environment uses fictional records and finite actions in an offline simulator. The first walking skeleton is one matched `department_report` triplet at seed 42.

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

The [offline pilot protocol](docs/pilot.md) defines the frozen assignment matrix, public request boundary, scripted checks and approval requirements.

See the [department report contract](docs/department-report.md) and the [research specification](docs/research-specification.md). Apache-2.0 remains proposed pending owner approval.
