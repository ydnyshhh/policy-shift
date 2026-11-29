"""Qualify a fresh inference key without changing the exact Phase A billing guard."""

from collections.abc import Callable
from decimal import ROUND_CEILING, Decimal
from urllib.parse import urlencode

from policyshift.m17.journal import Receipt
from policyshift.m17.plan import Plan
from policyshift.m17_live.preflight import (
    CAP,
    HISTORICAL,
    Billing,
    LiveClient,
    Preflight,
    preflight,
)
from policyshift.m17_live.request56 import PrecisionClient
from policyshift.research.followup_live import historical_controls
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study_live.settlement import generation_from


def _receipt_path(generation_id: str) -> str:
    return "/generation?" + urlencode({"id": generation_id})


def _scope(client: LiveClient) -> tuple[str, str | None, str]:
    data = client._request("/key").get("data")
    if not isinstance(data, dict):
        raise CollectionBlocked("key_workspace_identity_unverified")
    workspace, org, label = (data.get(k) for k in ("workspace_id", "organization_id", "label"))
    if (
        not isinstance(workspace, str)
        or not workspace
        or "organization_id" not in data
        or (org is not None and not isinstance(org, str))
        or not isinstance(label, str)
        or not label
        or data.get("is_management_key") is not False
        or data.get("is_provisioning_key") is not False
    ):
        raise CollectionBlocked("key_workspace_identity_unverified")
    return workspace, org, label


class _SplitClient(LiveClient):
    def __init__(
        self, inference: LiveClient, history: LiveClient, historical_receipts: frozenset[str]
    ) -> None:
        self.source = inference.source
        self.inference = inference
        self.history = history
        self.historical_receipts = historical_receipts

    def _request(
        self, path: str, *, body: bytes | None = None, authenticated: bool = True
    ) -> dict[str, object]:
        if body is None and (path == "/credits" or path in self.historical_receipts):
            return self.history._request(path, authenticated=authenticated)
        return self.inference._request(path, body=body, authenticated=authenticated)


def qualify(
    plan: Plan,
    inference: LiveClient,
    history: LiveClient,
    *,
    prior: Decimal,
    reconciled: Billing,
    anchor: Receipt | None,
    record: Callable[[Billing], None],
) -> tuple[PrecisionClient, Preflight]:
    """Use independent old-account evidence and issue only GETs before returning the transport."""
    new_scope = _scope(inference)
    old_scope = _scope(history)
    if (
        new_scope[:2] != old_scope[:2]
        or new_scope[2] == old_scope[2]
        or inference.source != history.source
    ):
        raise CollectionBlocked("distinct_study_key_in_original_workspace_required")
    paths = {_receipt_path(item.meter.generation) for item in historical_controls(HISTORICAL)}
    if anchor is not None:
        paths.add(_receipt_path(anchor.generation.meter.generation))
    samples: list[Billing] = []
    transport = PrecisionClient(_SplitClient(inference, history, frozenset(paths)), samples.append)
    evidence = preflight(plan, transport, prior=prior)
    remaining = CAP - prior
    before = evidence.after
    if (
        before.key_usage_usd != 0
        or before.key_byok_usage_usd != 0
        or before.key_limit_usd > remaining.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    ):
        raise CollectionBlocked("fresh_unused_key_with_remaining_study_limit_required")
    if (before.account_credits_usd, before.account_usage_usd) != (
        reconciled.account_credits_usd,
        reconciled.account_usage_usd,
    ):
        raise CollectionBlocked("account_usage_changed_after_reconciliation")
    if anchor is not None:
        raw = history._request(_receipt_path(anchor.generation.meter.generation))
        data = raw.get("data")
        if (
            not isinstance(data, dict)
            or data.get("cancelled") is not anchor.cancelled
            or generation_from(raw) != anchor.generation
        ):
            raise CollectionBlocked("historical_anchor_receipt_unverified")
    if transport.billing() != before:
        raise CollectionBlocked("billing_changed_between_preflight_and_launch")
    if any(sample.key_remaining_usd < remaining for sample in samples):
        raise CollectionBlocked("raw_study_key_headroom_below_remaining_cap")
    for sample in samples:
        record(sample)
    transport.record = record
    return transport, evidence
