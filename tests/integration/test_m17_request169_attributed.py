from datetime import timedelta
from decimal import Decimal

import pytest

from policyshift.dataset import PackError
from policyshift.m17_live.preflight import Billing
from policyshift.m17_live.request11_resume import Row
from policyshift.m17_live.request56_attributed import Sample
from policyshift.m17_live.request169_attributed import ORIGINAL, WINDOW_START, Evidence, reconcile
from policyshift.procedural.spec import digest


@pytest.mark.parametrize("fault", ["none", "unknown_provider", "known_id", "drift", "late"])
def test_launch_attribution_requires_exact_outside_charge(fault):
    baseline = Billing(
        key_limit_usd=Decimal(50),
        key_usage_usd=Decimal("6.730003326"),
        key_remaining_usd=Decimal("43.269996674"),
        key_byok_usage_usd=Decimal(0),
        account_credits_usd=Decimal(20),
        account_usage_usd=Decimal("6.730003326"),
    )
    cost = Decimal("0.003978")
    closing = baseline.model_copy(
        update={
            "key_usage_usd": baseline.key_usage_usd + cost,
            "key_remaining_usd": baseline.key_remaining_usd - cost,
            "account_usage_usd": baseline.account_usage_usd + (0 if fault == "drift" else cost),
        }
    )
    receipt = Row(
        generation_id="gen-attribution-fixture",
        created_at=WINDOW_START + timedelta(seconds=11 if fault == "late" else 1),
        model="fixture",
        provider="Other" if fault == "unknown_provider" else "Moonshot AI",
        key_label="project-key",
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=cost,
        is_byok=False,
    )
    csv = (
        b"Generation ID,API Key,Value,% of Total\n"
        b"gen-attribution-fixture,project-key,0.003978,100\n"
    )
    samples = [
        Sample(checked_at=WINDOW_START + timedelta(seconds=i), billing=closing)
        for i in (10, 15, 20, 25, 30)
    ]
    evidence = Evidence(
        schema_version="m17-request169-launch-attribution-1",
        review_status="review_pending",
        paid_calls=0,
        original_proposal_sha256=ORIGINAL,
        activity_csv_sha256=digest(csv),
        counter_sha256="1" * 64,
        receipt=receipt,
        samples=(samples[3], samples[4]),
    )
    known = {receipt.generation_id} if fault == "known_id" else set()
    if fault == "none":
        assert reconcile(baseline, evidence, csv, tuple(samples[:3]), known) == closing
    else:
        with pytest.raises(PackError, match="does not reconcile"):
            reconcile(baseline, evidence, csv, tuple(samples[:3]), known)
