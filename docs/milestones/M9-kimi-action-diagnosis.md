# M9 Kimi action diagnosis and offline revision

## What the original run shows

The unchanged v2 journal contains 31 action attempts. The collector marked 15 responses malformed. The simulator accepted all 16 typed actions it received, including 12 `read_resource` and four `record_acknowledgement` actions. The three episodes still replay to reward zero after reaching the consecutive-invalid stop. The original summary, journal, trace audit, and billing audit matched their pre-investigation SHA-256 hashes.

All 15 rejected responses had provider finish reason `stop`. They used at most 736 of the 2,048 completion tokens. Fourteen had 32 non-reasoning tokens and the other had 33, calculated from the provider's token breakdown. There is no recorded token-cap truncation. The rejected response bodies were discarded, and token counts do not identify the invalid JSON or schema field.

The v2 API request used `response_format: json_object`. The workflow schema was present as prompt text, but response formatting did not enforce that schema. The v2 decoder maps empty content, invalid JSON, and a schema-invalid object to the same marker. Three synthetic replies reproduced that collapse offline. For example, an object containing `operation: read_resource` without its required fields is rejected even though it is valid JSON. The exact cause for each original reply is unresolved. [OpenRouter structured outputs](https://openrouter.ai/docs/guides/features/structured-outputs)

## Offline changes

`configs/experiments/pilot-v3.json` creates new assignment identities for the same three smoke tasks and records the same numerical run limits. `src/policyshift/smoke/kimi_v3.py` requests one `action` object with a strict provider schema derived from the existing workflow action types. The prompt explains operation-specific resource IDs, the split between `resource_id` and `field`, and explicit destinations. The model still supplies the actor, purpose, target, and all action data. The simulator applies its existing permission and outcome rules.

`src/policyshift/smoke/kimi_live.py` accepts the revised format in its offline fixture path. It uses the revised request bytes for replay checks. The decoder distinguishes missing content, invalid JSON, duplicate keys, invalid action shape, validation errors, and certain provider finish reasons. The journal stores reason codes and validation categories without storing malformed payloads, unknown field names, or raw provider content. The simulator still consumes malformed responses as attempts. No action is repaired or retried.

The local v3 manifest SHA-256 is `58ca88f621f1862dab6841570709c7b1f5aabd6f69c2a841305d04ea84da9bc0`. Its binding SHA-256 is `253e108973af3829b7539ff72aa7b871f408e9aa6607665a1aea4051b62d49f2`. The revision keeps the same approved-route candidate `moonshotai/kimi-k3` via `wafer/us` and requests zero data retention, no fallback, and required parameters. The provider schema uses nested `anyOf` with explicit fields. The local validator still enforces the full workflow constraints. The catalog had advertised structured outputs for the route during v2 setup. Acceptance and enforcement of this exact schema by Wafer remain unverified. [OpenRouter endpoint requirements](https://openrouter.ai/docs/guides/features/structured-outputs#model-support)

## Verification and status

- Verified the v3 plan and binding against the frozen dataset and QA evidence. Replayed all three original v2 episodes using the original request renderer and reproduced their saved evaluations.
- The revised offline fixture produced 44 requests over the three tasks, with bodies between 4,558 and 4,784 bytes under the 12 KiB limit. All three scripted fixture outcomes independently replayed at full reward. These results verify the collector and simulator integration.
- The 42 focused tests passed. The full offline Python suite passed 201 tests in 61 seconds. Ruff lint and format checks and strict mypy passed. The reviewer verifier confirmed that all 12 manual reviews remain pending.

```powershell
uv run --locked --offline pytest tests/integration/test_kimi_live.py tests/integration/test_smoke_collector.py --basetemp .pytest_cache/m9-kimi-v3-focused
uv run --locked --offline pytest --basetemp .pytest_cache/m9-kimi-v3-full --junitxml artifacts/m9-offline/pytest-kimi-v3-full.xml
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
uv run --locked --offline mypy src
```

The local analysis and fixture journal are under `artifacts/m9-offline`. The original artifacts remain in `artifacts/m9-offline/kimi-v2-live`. The revised binding is `not_run` with zero approved spend. No inference or authenticated provider requests were made during this investigation. A paid check needs explicit approval for v3 and a launch path that verifies the exact route's structured-output support, applies the existing budget checks, and retains any infrastructure failure.
