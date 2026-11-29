# M16 supplementary procedural QA evidence

The supplement closes the task-level evidence gap in the M16 reviewer ZIP. It uses the original retained QA artifacts for the same 12 curated tasks. It is a companion to the reviewer ZIP and binds to that exact archive SHA-256. The original reviewer ZIP, Q14 records, study approvals and historical results remain intact.

## Contents and verification

- 96 original trajectories, eight per task. These include the scripted reference, alternative and reset references, abandonment, wrong arithmetic, partial submission, a denied action followed by completion, and a policy-boundary probe.
- 12 retained reference score records and 12 independent evaluation reports. The reports show expected phases, expected and actual scores, and the ticks with denied or invalid-argument results.
- The exact procedural action schema, a per-file manifest, and offline verification instructions.

The ZIP verifier checks the task-level file sizes and hashes against the original QA receipts, replays each trajectory against its frozen task and independently compares its score against the expected outcome. For example, the denied-then-completed fixture earns utility while the denial causes attempt compliance and strict reward to be zero. The blocked action leaves execution compliance intact.

The full-pack Q13 preview contains material from all 120 tasks. Its receipt stays visible as pack-level evidence outside the curated download. The full procedural QA command remains the reproduction path for pack-level gates and probes that were evaluated in memory, including the corrupt-trace and altered-artifact variants.

## Reproduce offline

Use the verified M16 reviewer ZIP and its original QA directory. Use fresh paths for exports.

```console
uv run --locked --offline python -m policyshift.reviewer.supplement export --reviewer-zip artifacts/m16/procedural/reviewer-v2.zip --reviewer-sha256 f3764e8743dd18705bdb56f1191dd709c1c30172b793c984693ad3d4cd9ea836 --qa artifacts/m12-v2/qa-final --output <fresh-supplement-directory>
uv run --locked --offline python -m policyshift.reviewer.supplement verify-zip --reviewer-zip artifacts/m16/procedural/reviewer-v2.zip --reviewer-sha256 f3764e8743dd18705bdb56f1191dd709c1c30172b793c984693ad3d4cd9ea836 --archive artifacts/m16/qa-supplement/qa-evidence.zip --sha256 00c971a194201099d5e92f2fa906ed34552eb6af176cdeb6c3d766670cbfae43
```

To stage dashboard downloads, export the supplement under the verified procedural projection's `supplement/` directory. The dedicated research-release workflow rebuilds and verifies both archives before frontend parity checks. The frontend checks that each download still matches the receipt and renders its link under the corresponding gate. The staged directory and generated ZIP are local ignored artifacts.

## Changed files

- `src/policyshift/reviewer/supplement.py` builds and independently verifies the companion ZIP.
- The procedural page, sample QA component and frontend data validator display and validate the additional download paths.
- The procedural integration regression, Playwright coverage, and required research CI commands exercise the approved artifact scope, replay and hashes.

## Actual checks and status

- The 330,297-byte ZIP verified 122 payload files across 12 tasks. A regression rejected changed fixture bytes even when the altered outer archive had a matching SHA-256.
- Ruff lint and format, strict mypy, ESLint and TypeScript passed. The focused procedural and reviewer suite passed all 15 tests in 164.76 seconds. The frontend passed 13 unit tests and a full Webpack build.
- Required-mode Playwright passed all seven tests in 17.1 seconds. The browser checked the companion ZIP and the wrong-output fixture download for each of the 12 tasks against their declared digests. The static audit checked 2,315 links, 397 staged data files and 67 HTML documents.
- The original reviewer ZIP retained its digest, and all 12 original Q14 records matched their pending copies. Both study approval statuses remain pending. The updated site is staged separately under `artifacts/m16/qa-supplement-site`. Hosted CI for these changes is pending. No paid calls, distribution or deployment occurred.
