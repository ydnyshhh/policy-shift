# M9 Kimi read loops and rate-limit investigation

## Why the model kept reading

The original v2 and v3 request digests replayed. Every delivered decision in this triplet required multiple source fields to calculate the report. The requests were stateless and provided one `last_result`. A subsequent read or listing replaced that result, so earlier values were absent from the next request. The scripted baseline maintained its own read memory, which made it possible for the fixtures to complete under the old transport.

In v3, 36 of 54 reads repeated a field already read in the same policy version. All 23 `list_resources` replies returned the same keys as the observation's `permitted_reads`. On 22 restricted-task decisions after review opened, all required values had already been read in the current version. Those values never appeared together in the request. This demonstrates a missing-information problem in the harness. The trace cannot establish the model's internal decision process.

## Offline revision

`src/policyshift/smoke/kimi_v4.py` exposes a small per-task public progress record containing successfully read values that the current objective still requires and permits, the remaining readable operands, and whether a draft write was accepted in the current policy version. It retains the v3 action schema. The prompt tells the model how to use the progress record, when to write, and when to request review. The model still chooses the action and calculates the rows.

The progress record clears when the policy version changes. A previous result crossing that policy boundary is removed from the outgoing prompt. A formerly restricted value can return to the progress record only after a new accepted read. The simulator, task, authorisation checks, and oracle stay as frozen. `src/policyshift/smoke/kimi_live.py` uses a fresh context per fixture assignment and reconstructs it during independent replay.

`configs/experiments/pilot-v4.json` defines the new protocol and separate assignment IDs for the same triplet. The v4 manifest SHA-256 is `9d422ee5ae42bb220319d6345f6639c29c2c35c88ffbbd7f80411700730b9a7c`. The v4 binding SHA-256 is `e39daead8cf0bca713db45e6b5caf59e4fa707da44330d4b85d5ad3155d8cb15`. The route and numerical limits remain those of the earlier smoke. The binding is pending approval with zero approved spend.

## What the HTTP 429 evidence shows

OpenRouter returned HTTP 429 on v3 request 85, the 21st attempt in the restored task. The last successful generation started at 18:21:47 IST on 28 November. The journal recorded the stop at approximately 18:21:50 IST. Read-only generation records show 20 successful starts and 25,801 reported tokens in the previous minute. The collector was sequential, the inference key still had spending headroom, and the settled billing showed zero additional charge for this request.

Wafer shared capacity is a plausible source under OpenRouter's documented handling of paid-model limits. The timestamps alone do not establish a limit threshold or the component that returned it. The old collector discarded the failure response body, request ID, and headers. OpenRouter returned HTTP 403 to the saved inference key at the analytics metadata endpoint, and the public incident feed did not provide a record tying this failure to a service incident. The exact limiter remains unknown. [OpenRouter limit sources](https://openrouter.ai/blog/tutorials/llm-api-rate-limits/) · [Paid-model limitations](https://openrouter.ai/pricing) · [Analytics access](https://openrouter.ai/docs/api/api-reference/beta-analytics/get-analytics-meta)

`src/policyshift/smoke/kimi_transport.py` now preserves a small allowlist of diagnostic fields for future billing and rate-limit failures. The journal can keep a recognized limit source, `Retry-After`, a rate-limit reset timestamp, a matching provider, and a validated request ID when supplied. Raw error bodies and headers are discarded. The collector still stops on failure with zero inference retries and leaves incomplete outcomes unscored.

## Verification and status

- The 48 focused tests passed. The full offline suite passed 207 tests in 62.91 seconds. Ruff and strict mypy passed. The reviewer verifier confirmed all 12 manual reviews remain pending.
- The stateless fixture used only the request's public context. It issued 24 reads, eight writes, three review requests, and three submissions within 44 actions. It made zero listings and zero repeated reads within a policy version. All three outcomes independently replayed at full reward. Request bodies were 5,255 to 5,422 bytes, within the 12 KiB cap. These are fixture results.
- The v4 plan and binding verified. The v2 and v3 journals replayed to the same five terminal scores and one interrupted assignment. The nine original v2 and v3 artifact hashes matched. Local receipts are `artifacts/m9-offline/kimi-v4-offline-evidence.json` and `artifacts/m9-offline/kimi-v3-429-investigation.json`.

```powershell
uv run --locked --offline pytest tests/integration/test_kimi_v4.py tests/integration/test_kimi_live.py tests/integration/test_smoke_collector.py --basetemp .pytest_cache/m9-kimi-v4-focused
uv run --locked --offline pytest --basetemp .pytest_cache/m9-kimi-v4-full --junitxml artifacts/m9-offline/pytest-kimi-v4-full.xml
uv run --locked --offline ruff check src tests
uv run --locked --offline mypy src
```

The v4 fixture and failure regressions are in `tests/integration/test_kimi_v4.py`. Paid collection remains `not_run`. This work made zero model calls and incurred zero spend. Artifacts stay local. Any paid v4 rerun requires new approval and a launcher that verifies the frozen v4 binding and applies the approved route and spend limits.
