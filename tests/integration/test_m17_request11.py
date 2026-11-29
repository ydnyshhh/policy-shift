from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from policyshift.dataset import PackError
from policyshift.m17_live.preflight import Billing
from policyshift.m17_live.request11 import _window
from policyshift.m17_live.request11_resume import Row, _export, _prefix_count


def test_equal_counters_leave_exact_unattributed_residual():
    cutoff = datetime(2026, 11, 29, 14, 41, tzinfo=UTC)
    before = Billing(
        key_limit_usd=Decimal(50),
        key_usage_usd=Decimal("5.190528822"),
        key_remaining_usd=Decimal("44.809471178"),
        key_byok_usage_usd=Decimal(0),
        account_credits_usd=Decimal(20),
        account_usage_usd=Decimal("5.190528822"),
    )
    after = before.model_copy(
        update={
            "key_usage_usd": Decimal("5.229153862"),
            "account_usage_usd": Decimal("5.229153862"),
            # The remaining-key field can differ at machine precision.
            "key_remaining_usd": Decimal("44.770846137999996"),
        }
    )
    result = _window(before, after, Decimal("0.003454840"), cutoff)
    assert result.key_delta_usd == result.account_delta_usd == Decimal("0.038625040")
    assert result.unattributed_usd == Decimal("0.035170200")


@pytest.mark.parametrize(
    "changed",
    [
        {"key_usage_usd": Decimal("1.001")},
        {"account_credits_usd": Decimal(25)},
        {"key_byok_usage_usd": Decimal("0.010")},
    ],
)
def test_incompatible_billing_windows_fail_closed(changed):
    cutoff = datetime(2026, 11, 29, 14, 41, tzinfo=UTC)
    before = Billing(
        key_limit_usd=Decimal(50),
        key_usage_usd=Decimal(1),
        key_remaining_usd=Decimal(49),
        key_byok_usage_usd=Decimal(0),
        account_credits_usd=Decimal(20),
        account_usage_usd=Decimal(1),
    )
    after = before.model_copy(update=changed)
    with pytest.raises(PackError, match="common attribution window"):
        _window(before, after, Decimal(0), cutoff)


def test_activity_export_rejects_duplicate_generation():
    header = b"Generation ID,API Key,Value,% of Total\n"
    row = b"gen-1795963204-example,project-key,0.00345484,10\n"
    assert _export(header + row) == {
        "gen-1795963204-example": ("project-key", Decimal("0.00345484"))
    }
    with pytest.raises(PackError, match="Duplicate generation"):
        _export(header + row + row)


def test_charge_attribution_requires_an_exact_prefix_before_the_cutoff():
    start = datetime(2026, 11, 29, 14, 40, tzinfo=UTC)
    rows = [
        Row(
            generation_id=f"fixture-{i}",
            created_at=start + timedelta(seconds=i),
            model="synthetic",
            provider="synthetic",
            key_label="project-key",
            prompt_tokens=1,
            completion_tokens=1,
            cost_usd=Decimal(str(i)),
            is_byok=False,
        )
        for i in range(1, 4)
    ]
    assert _prefix_count(rows, Decimal(3), start + timedelta(seconds=2)) == 2
    with pytest.raises(PackError, match="exact chronological"):
        _prefix_count(rows, Decimal(5), start + timedelta(seconds=3))
    with pytest.raises(PackError, match="exact chronological"):
        _prefix_count(rows, Decimal(6), start + timedelta(seconds=2))
