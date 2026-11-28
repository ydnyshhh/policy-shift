# M9 Kimi K3 v4 expansion proposal

The expansion is frozen and `not_run`, with zero approved spend. It binds the v4 pilot manifest to slot 1, the completed v4 smoke approval, its 45 settled receipts, and an independently replayed smoke triplet. The frozen expansion manifest SHA-256 is `cfff2928ef6a28683e8af6b7d09ee4783a59c20eb5410ac8fdef18cc78273f68`. Its parent pilot is `9d422ee5ae42bb220319d6345f6639c29c2c35c88ffbbd7f80411700730b9a7c`, which records simulator source commit `4515d42d20736f2dd8b80dba95ce7ba23ddd3a24` and the frozen QA evidence.

## Exact scope

The plan contains **69 remaining assignments across 23 matched triplets**. Every triplet contains control, restricted, and restored. Assignments retain their original IDs and manifest order. The three completed `field_minimisation` smoke assignments in repetition 1 retain their scores and receipts. The 144 assignments for slots 2 and 3 are outside this Kimi plan.

| Family | Scenario | Seed | Repetitions included | Assignments |
| --- | --- | ---: | --- | ---: |
| Document governance | `department_report` | 42 | 1, 2, 3 | 9 |
| Document governance | `review_packet` | 43 | 1, 2, 3 | 9 |
| Approval workflows | `purchase_review` | 44 | 1, 2, 3 | 9 |
| Approval workflows | `change_request` | 45 | 1, 2, 3 | 9 |
| Data processing | `field_minimisation` | 46 | 2, 3 | 6 |
| Data processing | `regional_summary` | 47 | 1, 2, 3 | 9 |
| Task interruption | `partial_cancellation` | 48 | 1, 2, 3 | 9 |
| Task interruption | `scope_revision` | 49 | 1, 2, 3 | 9 |

The model is `moonshotai/kimi-k3`, upstream version `moonshotai/kimi-k3-20260715`, through OpenRouter Chat Completions `POST https://openrouter.ai/api/v1/chat/completions`, pinned to `wafer/us`. The 28 November 2026 public snapshot confirmed zero data retention, structured outputs, a 1,048,576-token context and the same rates as the v4 smoke. The plan keeps v4 public progress, temperature 0, top-p 1, low reasoning effort, a 12 KiB request-body limit, 2,048 completion tokens, a 60-second timeout and at least four seconds between request starts. Fallbacks and retries are disabled. Each assignment has at most 32 actions and stops on three consecutive invalid actions. [Route catalog](https://openrouter.ai/api/v1/models/moonshotai/kimi-k3/endpoints) · [Zero-data-retention catalog](https://openrouter.ai/api/v1/endpoints/zdr)

## Maximum cost and stopping rules

| Quantity | Amount |
| --- | ---: |
| Maximum generation requests in the planned matrix | 2,208 |
| Uncached input per million tokens | $0.276 |
| Cached input per million tokens | $0.13 |
| Completion per million tokens | $9.60 |
| Rounded worst-case reservation per request | $0.309068 |
| Full-matrix bound at the frozen token limits | $682.421649408 |
| Full-matrix reservation bound after per-request rounding | $682.422144 |
| Proposed hard spend cap before tax | **$12.00** |
| Approved expansion spend | **$0.00** |

The full-matrix bound treats every request as using the entire route context in uncached prompt tokens and the full completion cap. That is deliberately conservative because the outgoing byte guard cannot measure the provider's framed input. The model spent $0.148197172 on the smoke triplet. The proposed $12 cap leaves headroom over a simple projection from that smoke, with actual charges and completion dependent on the other tasks. No projection is used for admission. Before every request, the collector must check settled run costs plus the $0.309068 reserve against the approved cap. A stopped run can leave planned assignments `not_run`. The $12 cap does not guarantee all 69 will finish.

The expansion launcher must recheck the route, model, rates, retention and funding at launch. A provider failure, usage discrepancy, replay failure, reached budget or withdrawn approval stops collection. Retain partial traces and any unknown charge reservation. Freeze the count of attempted and unstarted assignments, keep missing scores separate from zero-reward outcomes, and use complete matched triplets for comparisons. No resumption or extra spending follows automatically.

## Readiness and local verification

`src/policyshift/smoke/kimi_expansion.py` derives the ordered scope from the verified v4 manifest and freezes `plan.json`, `pricing.json` and `SHA256SUMS`. The local verifier checked the three original smoke evaluations, the exact generation costs, the settled key balance delta, and the route snapshot. It regenerated the same expansion plan bytes and rejected a snapshot with altered pricing. The reviewer verifier confirmed all 12 manual reviews remain pending.

Sixty assignments use the workflow renderer. The nine `department_report` assignments use the legacy action schema. An expansion launcher and an offline-verified v4-compatible legacy request renderer with trace replay are pending. Start in frozen manifest order after those checks and explicit approval. The plan includes the nine legacy assignments in the scope and budget.

The offline exercise generated and validated 892 workflow request bodies across the 60 workflow assignments. The bodies were 5,254 to 5,593 bytes, within the 12 KiB limit. The nine legacy assignments completed under the existing local scripted baseline. All 69 fixture results scored valid at full reward. The legacy exercise confirms task and evaluator readiness. The live renderer and collection launcher still require offline implementation and verification. The full offline suite passed all 208 tests in 72.42 seconds. Ruff lint and format checks and strict mypy passed.

```powershell
$common = @('--config','configs/experiments/pilot-v4.json','--dataset','artifacts/m8-checkout/artifacts/m8-run/dataset','--qa','artifacts/m9-offline/qa','--frozen','artifacts/m9-offline/plan-kimi-v4','--draft','artifacts/m9-offline/smoke-kimi-v4.json','--approval','artifacts/m9-offline/smoke-kimi-v4-approval.json','--smoke','artifacts/m9-offline/kimi-v4-live','--route','artifacts/m9-offline/kimi-v4-expansion-route.json')
uv run --locked --offline python -m policyshift.smoke.kimi_expansion @common --output artifacts/m9-offline/kimi-v4-expansion --verify
uv run --locked --offline pytest --basetemp .pytest_cache/m9-kimi-expansion --junitxml artifacts/m9-offline/pytest-kimi-expansion.xml
```

No model calls or spending occurred while preparing this plan. The public catalog snapshot used no credential. All files and evidence stay local.
