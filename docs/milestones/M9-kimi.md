# M9 Kimi K3 smoke setup

The revised smoke uses the same `field_minimisation` triplet at seed 46, slot 1 and repetition 1. The v2 plan assigns separate identities and keeps the 213 expansion assignments outside this smoke. The original v1 plan still verifies. The v2 manifest SHA-256 is `9d841280f2e0c0b35db757232b540502027eb56baf59151e7b304e3ee273a7f8`. It uses the previously verified simulator and QA evidence. The separate Kimi binding hashes the request tooling and is saved under `artifacts/m9-offline/smoke-kimi-v2.json`.

## Request and spending limits

The model is `moonshotai/kimi-k3` at OpenRouter Chat Completions with the `wafer/us` route pinned to `moonshotai/kimi-k3-20260715`. Fallbacks are disabled and zero data retention is required. The public route lists $0.276 per million uncached input tokens, $0.13 per million cached input tokens and $9.60 per million completion tokens on 28 November 2026. [Route metadata](https://openrouter.ai/api/v1/models/moonshotai/kimi-k3/endpoints) · [Zero-data-retention endpoints](https://openrouter.ai/api/v1/endpoints/zdr)

The input guard measures the full canonical UTF-8 request body and rejects it above 12,288 bytes. OpenRouter reports billable prompt tokens after the request. The v2 plan records the route's 1,048,576-token context as its provider ceiling. The request asks for low reasoning effort and up to 2,048 total completion tokens, including reasoning, to leave space for the final JSON action. The run retains the three 32-action task caps, the limit of three consecutive invalid actions, the 60-second timeout and zero retries. [Kimi K3 reasoning](https://forum.moonshot.ai/t/kimi-k3-is-here-our-most-capable-model/480) · [Chat Completions parameters](https://openrouter.ai/docs/api/api-reference/chat/create-a-chat-completion)

The proposed total cap is $2.25 USD before tax. At the published output rate, 96 responses at the completion cap alone would cost about $1.89. The request-size guard does not convert UTF-8 bytes into provider tokens. To enforce the dollar cap, use a dedicated inference key limited to the approved amount with no reset and BYOK spend included. Verify the limit and remaining balance through the current-key endpoint before launch. OpenRouter documents checking worst-case input plus maximum output cost against the remaining key limit before routing. Keep requests sequential and stop on budget rejection, uncertain charges or mismatched routing. A capped run may stop before all three tasks finish. [OpenRouter spending controls](https://openrouter.ai/blog/tutorials/ai-agent-infinite-loop/) · [Current key endpoint](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key)

## Offline verification

- `policyshift.experiments verify-plan` verified v1 and v2 against the frozen dataset and QA receipts. `policyshift.smoke.kimi --verify` verified the saved binding and rejected a copy with a changed input limit.
- The targeted suite passed 13 tests, including the UTF-8 byte boundary and unchanged GLM fixture behavior. A scripted fixture exercise generated 44 Kimi request bodies across the three tasks. Measured bodies were 6,720 to 6,946 bytes. The oracle validated all three scripted outcomes. See `artifacts/m9-offline/kimi-v2-fixture-sizes.json` for the size measurements.
- The full offline Python suite passed all 172 tests in 63.91 seconds, including the Windows junction regression. See `artifacts/m9-offline/pytest-kimi-full.xml`.
- Ruff lint and format checks and strict mypy passed. The installed reviewer verifier confirmed that all 12 manual reviews remain pending.

Run the checks with the local M8 dataset and the original M9 QA evidence. Bindings are created exclusively and verified byte-for-byte.

```powershell
$common = @('--dataset', 'artifacts/m8-checkout/artifacts/m8-run/dataset', '--qa', 'artifacts/m9-offline/qa')
$source = '4515d42d20736f2dd8b80dba95ce7ba23ddd3a24'
$config = 'configs/experiments/pilot-v2.json'
$plan = 'artifacts/m9-offline/plan-kimi-v2'
$binding = 'artifacts/m9-offline/smoke-kimi-v2.json'
uv run --locked --offline python -m policyshift.experiments verify-plan @common --config $config --source-commit $source --plan $plan
uv run --locked --offline python -m policyshift.smoke.kimi @common --config $config --plan $plan --binding $binding --verify
uv run --locked --offline pytest --basetemp .pytest_cache/m9-kimi-full --junitxml artifacts/m9-offline/pytest-kimi-full.xml
```

`configs/experiments/pilot-v2.json` defines the revised plan. `src/policyshift/smoke/kimi.py` builds size-checked requests and freezes the route binding. `src/policyshift/smoke/collector.py` shares the public turn renderer with both models. `tests/integration/test_smoke_collector.py` adds the size and routing cases.

The smoke remains `not_run`. There were zero model requests, charges or model trajectories. Approval for this exact route and cap, a verified capped key, and a live transport with usage reconciliation remain pending. The GLM approval applies to that earlier binding. The artifacts are local and manual review remains pending.
