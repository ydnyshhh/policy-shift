# M9 OpenRouter smoke-test proposal

The proposed binding is OpenRouter `z-ai/glm-4.7-flash`, pinned to `cloudflare` at `POST https://openrouter.ai/api/v1/chat/completions`. The public catalog lists the route as serving `z-ai/glm-4.7-flash-20260119`. The frozen plan digest remains `8b89023a21e56426b3aa76ec95ed799de3bdd35bdf98f6f5cfaf95711249f112`. Scope remains the three `field_minimisation` variants at seed 46, slot 1, repetition 1.

The 28 November 2026 route snapshot was USD 0.0605 per million input tokens and USD 0.40 per million output tokens. The 96-request upper bound is USD 0.067239936 before tax at the frozen token limits. The proposed cap is USD 0.07 against existing credits. Rounding the reservation for each request up to a microdollar gives a USD 0.067296 ledger bound. [Model and route](https://openrouter.ai/z-ai/glm-4.7-flash) · [Route metadata](https://openrouter.ai/api/v1/models/z-ai/glm-4.7-flash/endpoints) · [OpenRouter pricing](https://openrouter.ai/pricing)

## Offline verification

- `uv run --locked --offline pytest --basetemp .pytest_cache/m9-openrouter-tests --junitxml artifacts/m9-offline/pytest-smoke-openrouter.xml` passed all 170 tests in 72.33 seconds. The 11 collector cases cover the frozen triplet and provider settings, simulated replay, malformed actions, missing usage, mismatched provider, timeouts, unexpected cost, input preflight, and budget exhaustion.
- The successful fixture exercise returned 44 fixture replies and three independently replayed full-reward outcomes. The journal labels each record `offline_fixture`. Fixture usage and costs are test data.
- Ruff lint and format checks passed. Strict mypy passed across 29 source files. The installed reviewer verifier confirmed all 12 selected records remain pending.
- The following preflight verified the exact frozen cohort and QA evidence. It returned `not_run`, zero provider requests and zero spend, with three blockers. The OpenRouter binding is awaiting approval, the API key is absent from the process, and model-aware input admission has no verified implementation.

```powershell
uv run --locked --offline python -m policyshift.smoke --dataset artifacts/m8-checkout/artifacts/m8-run/dataset --qa artifacts/m9-offline/qa --config configs/experiments/pilot-v1.json --plan artifacts/m9-offline/plan
```

## Implementation and remaining work

`src/policyshift/smoke/` contains the preflight and offline collector. It renders the public turn, pins Cloudflare with fallback disabled, requests JSON, reserves spend against the proposed limit, and journals sanitized actions and usage. `tests/integration/test_smoke_collector.py` uses fixture transport and replays its saved action journal against the existing oracle. The proposal, preflight output and test results are local ignored artifacts.

A live transport is still needed. Before launch, approval must name this model, route and cap, the key must be available locally, and input admission must include provider framing. The frozen 8,192-token input bound applies before sending each request. Live behavior, account access and billed costs remain unverified. All manual reviews remain pending.
