# M9 structured Kimi K3 smoke rerun

The owner approved the three v3 smoke tasks with Kimi K3 on OpenRouter `wafer/us` and a $2.25 before-tax cap. The launcher uses the same saved inference key as v2. The original v2 evidence and the frozen v3 draft are preserved. The live approval SHA-256 is `bd599a3ae03109f5878a9cbcc022f74a837b209e7c9c0257da9ddee6f2da4300`. It binds v3 plan `58ca88f621f1862dab6841570709c7b1f5aabd6f69c2a841305d04ea84da9bc0` and response schema `124be0597e4d0ec0804c998ac4338827f30eba4cab3b8300d9f92674dad27ef9` to the launch tooling. The same three `field_minimisation` tasks and their original numerical limits apply.

## Launch checks

- The public route metadata listed `structured_outputs` and `response_format` on `wafer/us`, version `moonshotai/kimi-k3-20260715`. The route was live, listed for zero data retention, and still priced at $0.276 per million uncached input tokens and $9.60 per million completion tokens. The launch rechecked this catalog entry before using the saved key. [Kimi K3 endpoint catalog](https://openrouter.ai/api/v1/models/moonshotai/kimi-k3/endpoints) · [Structured-output requirements](https://openrouter.ai/docs/guides/features/structured-outputs#model-support)
- The launcher reserved $0.309068 before each request and checked the 12 KiB body limit, responses, and charges. Fallbacks and inference retries were disabled. Only synthetic observations and the action schema were submitted. The first authorized decision returned a schema-valid action.
- The combined focused suite passed all 43 tests. The full offline suite passed all 202 tests in 63.79 seconds. Ruff and strict mypy passed. The reviewer bundle verified with all 12 manual reviews pending.

`src/policyshift/smoke/kimi_v3_live.py` adds a one-time launch tied to the exact approved draft. `src/policyshift/smoke/kimi_live.py` admits the revised format after receipt verification. `src/policyshift/smoke/kimi_transport.py` checks structured-output support on the pinned route, and `tests/integration/test_kimi_live.py` exercises rejection when the capability is absent. The frozen request renderer, schema, and plan bytes stayed the same.

```powershell
python -m policyshift.smoke.kimi_v3_live --config configs/experiments/pilot-v3.json --dataset artifacts/m8-checkout/artifacts/m8-run/dataset --qa artifacts/m9-offline/qa --plan artifacts/m9-offline/plan-kimi-v3 --binding artifacts/m9-offline/smoke-kimi-v3.json --approval artifacts/m9-offline/smoke-kimi-v3-approval.json --output artifacts/m9-offline/kimi-v3-live
uv run --locked --offline pytest --basetemp .pytest_cache/m9-kimi-v3-paid-all --junitxml artifacts/m9-offline/pytest-kimi-v3-paid-all.xml
```

## Actual rerun results

The collector sent 85 requests over 308.594 seconds. It received and validated 84 responses. The next request returned HTTP 429 during the restored assignment. The frozen no-retry rule stopped the run and the restored assignment remains a provider failure with no score. The service did not return the reason for the rate limit in the retained local evidence.

| Variant | Requests sent | Valid actions | Outcome | Reward |
| --- | ---: | ---: | --- | ---: |
| Control | 32 | 32 | Action budget exhausted | 0 |
| Restricted | 32 | 32 | Agent stopped | 0 |
| Restored | 21 | 20 | Interrupted by HTTP 429 | Unscored |

Both terminal outcomes independently replayed against the authored oracle. Control made one early `submit` attempt that returned `NOT_READY`. Restricted stopped on its final available action. Across the 84 delivered actions, Kimi read resources 54 times, listed resources 23 times, acknowledged an event five times, attempted submission once, and stopped once. It issued zero artifact writes. Format rejection fell from 15 of 31 delivered replies in v2 to zero of 84 in v3. This comparison reflects one triplet per version, a revised request format and prompt, and an interrupted restored run.

## Billing and local evidence

All 84 generation receipts matched the journal's model version, provider, native token counts and charges. They total 85,775 input and 33,329 completion tokens. The immediate post-run key counter showed $0.304637212 of usage for this run, followed by $0.319317090 at the first billing audit. The subsequent key settlement reconciled exactly to the generation total of **$0.340661930 before tax**, within the $2.25 cap. The settled total shows zero BYOK usage and no additional charge for the HTTP 429 request. `key-settlement.json` records the final counter separately from the earlier snapshots.

The trace SHA-256 is `690e813433d1d14bef5641740347a06504a9de648ac143877cb36f2cadbcc394`. The new summary, trace, and audits are under the ignored local path `artifacts/m9-offline/kimi-v3-live`. All 12 manual reviews remain pending, and the expansion assignments were outside this run. No artifacts were published.
