# Reviewer dashboard

The static dashboard reads a verified M5 reviewer bundle. Its overview distinguishes the full-pack QA totals from the selected reviewer samples. The sample explorer supports task ID search and filters for workflow, variant and manual review status. Each task shows its agent-facing instructions, reviewer-only ground truth, recorded reference score, and QA receipts. The matched comparison shows differences from the control and links each variant to its evidence. The reference timeline shows recorded event types, policy versions and result codes. The methodology page explains the reward and evidence scope. The downloads page lists the approved reviewer files with their byte counts and SHA-256 digests.

## Build from a local draft

Run the M5 bundle commands in the [README](../README.md), then project the verified bundle into a fresh output directory. When updating an M6 workspace, move the existing `dashboard/public/data` outside the dashboard before exporting again. M7 validates the new matched-triplet index at build time.

```console
uv run --locked --offline policyshift export dashboard --reviewer artifacts/curated-reviewer --output dashboard/public/data
cd dashboard
pnpm install --frozen-lockfile
pnpm lint
pnpm typecheck
pnpm test
pnpm build
pnpm preview
```

Use Node 24.22.3 and pnpm 11.25.0. The initial dependency install can require registry access. The build validates schemas, cross-checks counts and references, verifies download checksums, and writes the static site to `dashboard/out`. The preview serves the built files on the loopback address printed by the command. Set `NEXT_PUBLIC_BASE_PATH` to a path starting with `/` for a subdirectory build, and use the same setting when previewing.

For the browser checks, provision Chromium once and run the tests against the static site.

```console
pnpm exec playwright install chromium
pnpm test:browser
```

Set `POLICYSHIFT_BROWSER_EXECUTABLE` to an existing compatible Chromium or Chrome executable to use that browser. The browser tests exercise desktop and mobile navigation, matched comparisons, expanded events, QA evidence, and raw checksums against the actual reviewer projection. The intentionally failing gate fixture is confined to the test suite.

## Data boundary

The Python projection verifies the input bundle and copies an explicit set of reviewer artifacts. The comparison digest covers the shared reviewer source records, and Q10 provides the recorded matched-fixture check. The timeline carries only the approved event fields. Full initial simulator state, full action arguments, state snapshots, and per-episode evaluator diagnostics are outside the projection. Generated data, static output, and browser evidence are ignored by Git. The site includes reviewer-only content and stays local while manual review is pending. Individual task records identify deterministic reference runs. Model results, generation timestamps, and calibrated difficulty are unavailable in this draft.
