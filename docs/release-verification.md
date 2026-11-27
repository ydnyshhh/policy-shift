# Reproduce the local reviewer release

Run these commands in a fresh local checkout of the checkpoint being verified. Use Python 3.12.11, uv 0.7.15, Node 24.22.3, and pnpm 11.25.0. The initial dependency and Chromium installation can require registry access. Once provisioned, the Python commands run offline and the browser tests use a loopback server.

The deliverables are the full dataset directory, the allowlisted reviewer directory with its ZIP, and the static dashboard. The dataset's trusted subtree and full QA logs are local verification evidence. Keep the entire release local while human review and permission to share remain pending.

## Install and test the Python package

```console
uv sync --locked --no-editable
uv run --locked --offline --no-editable policyshift --help
uv run --locked --offline --no-editable ruff check .
uv run --locked --offline --no-editable ruff format --check .
uv run --locked --offline --no-editable mypy --no-incremental src scripts/verify_static_release.py
uv run --locked --offline --no-editable pytest --junitxml=artifacts/m8-run/pytest.xml
```

With a populated uv cache, `uv sync` also accepts `--offline`. If pytest needs a custom `--basetemp`, first create its parent directory. On Windows, running the filesystem regression requires permission to create a test junction in the scratch directory.

## Regenerate and verify the draft

```console
uv run --locked --offline --no-editable policyshift dataset build --config configs/generation/initial-v1.json --output artifacts/m8-run/dataset
uv run --locked --offline --no-editable policyshift dataset verify --dataset artifacts/m8-run/dataset
uv run --locked --offline --no-editable policyshift run reference --dataset artifacts/m8-run/dataset --output artifacts/m8-run/reference
uv run --locked --offline --no-editable policyshift run evaluate --dataset artifacts/m8-run/dataset --run artifacts/m8-run/reference --output artifacts/m8-run/evaluation
uv run --locked --offline --no-editable policyshift qa run --dataset artifacts/m8-run/dataset --output artifacts/m8-run/qa
uv run --locked --offline --no-editable policyshift dataset verify --dataset artifacts/m8-run/dataset --qa artifacts/m8-run/qa
uv run --locked --offline --no-editable policyshift review prepare --dataset artifacts/m8-run/dataset --output artifacts/m8-run/pending-reviews
uv run --locked --offline --no-editable policyshift export reviewer --draft --dataset artifacts/m8-run/dataset --qa artifacts/m8-run/qa --reviews artifacts/m8-run/pending-reviews --output artifacts/m8-run/reviewer
uv run --locked --offline --no-editable policyshift export verify-reviewer --bundle artifacts/m8-run/reviewer
uv run --locked --offline --no-editable policyshift export dashboard --reviewer artifacts/m8-run/reviewer --output dashboard/public/data
```

Each generated output directory must be fresh. The evaluator replays every saved reference and writes its independent result. Dataset verification recalculates QA totals from the receipts. Reviewer verification checks the archive's internal paths, contents, checksums and evidence links. The export command without `--draft` should exit nonzero and leave its proposed output directory absent.

To verify reproducibility, repeat the dataset build, QA run, pending review preparation, reviewer export and dashboard projection with a different output prefix. Compare paths and SHA-256 for the dataset, pending review, reviewer and dashboard data directories, and for the QA summary, receipts and fixture evidence. The reviewer ZIPs should match byte for byte when the package source revision, lockfiles and inputs match. The trusted QA reference runs and evaluation files carry fresh run and episode identifiers. Compare their ordered events and scores separately from those identifiers.

## Verify the static dashboard

From `dashboard/`, provision the locked dependencies and run the checks.

```console
pnpm install --frozen-lockfile
pnpm exec playwright install chromium
pnpm lint
pnpm typecheck
pnpm test
pnpm build
pnpm test:browser
```

Use `POLICYSHIFT_BROWSER_EXECUTABLE` to point the browser test at an existing Chromium or Chrome installation. For a subdirectory build, use the same `NEXT_PUBLIC_BASE_PATH` when building, testing and previewing.

From the repository root, verify the static HTML links and check that the paths and SHA-256 hashes of the built data match the dashboard projection.

```console
uv run --locked --offline --no-editable python scripts/verify_static_release.py
```

For a subdirectory build, pass its mount path as `--base-path`. The audit scans generated HTML anchors and local resource references. Browser tests cover interactive navigation and downloads. View the draft locally with `pnpm preview` from `dashboard/`.

See the [recorded M8 results](milestones/M8.md) for measured counts, timings, hashes and limitations.
