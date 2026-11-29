"""Bind the exact initial Phase A approval to fresh read-only evidence."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from re import fullmatch
from time import monotonic, sleep
from typing import Literal
from urllib.parse import urlencode

from pydantic import AwareDatetime

from policyshift.core import Contract, JsonValue
from policyshift.dataset import Digest, PackError, _json_line, _read
from policyshift.m17.journal import Money
from policyshift.m17.plan import Plan, encode, historical_reserve
from policyshift.procedural.spec import digest
from policyshift.research.followup_live import historical_controls
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import ProviderHTTPFailure, money, tokens
from policyshift.study_live.settlement import (
    SETTLEMENT_BACKOFF_SECONDS,
    SETTLEMENT_RETRY_WINDOW_SECONDS,
    Client,
    Generation,
    generation_from,
)

PLAN_SHA = "c09b76e1da9c547dfa2bec7c56d6e8c1a4f17a9054f19ae7f2d6165bb07d3920"
PHASE_SHA = "c6cfc9f190d33d1405515912e98fed1067527f27e257ff355ad74e45185ac4b4"
PACKET_SHA = "1577fc656169eb8430853f1a91afe82c33278422abc1f8edbb6f1b14e7056923"
CONTROLS_SHA = "951de747b96f62d2abb6864a94606106257e2485750c64374f3fb746525af95b"
CAP = Decimal("5.000000")
TARGET = Path("artifacts/m17/phase-a")
PACKET = Path("artifacts/m17/stage-a-approval/preparation.json")
HISTORICAL = Path("artifacts/m14/commissioning-resumed/commissioning.sqlite3")
MAX_REQUESTS = 24 * 64
type Source = Literal["synthetic_qa_fixture", "openrouter_model_episode"]


class Billing(Contract):
    key_limit_usd: Money
    key_usage_usd: Money
    key_remaining_usd: Money
    key_byok_usage_usd: Money
    account_credits_usd: Money
    account_usage_usd: Money
    reset: Literal["none"] = "none"

    @property
    def credit_remaining(self) -> Decimal:
        return self.account_credits_usd - self.account_usage_usd


class RouteEvidence(Contract):
    endpoint: str
    model: str
    upstream: str
    provider: str
    context_tokens: int
    provider_completion_limit: int
    prices: dict[str, str]
    structured_outputs: Literal[True] = True
    zdr: Literal[True] = True


class Preflight(Contract):
    source: Source
    plan_sha256: Digest
    scope_sha256: Digest = PHASE_SHA
    approval_packet_sha256: Digest = PACKET_SHA
    checked_at: AwareDatetime
    route: RouteEvidence
    route_sha256: Digest
    controls: tuple[Generation, ...]
    before: Billing
    after: Billing
    funding: Literal["existing_prepaid_credits"] = "existing_prepaid_credits"
    new_credit_purchase_usd: Literal[0] = 0
    inference_markup_usd: Literal[0] = 0
    maximum_inference_usd: Money = CAP
    reserve_per_request_usd: Money


class LookupEvent(Contract):
    outcome: Literal["pending", "error", "receipt"]
    receipt: Generation | None = None
    reason: str | None = None
    detail: dict[str, JsonValue] | None = None
    elapsed_ms: int


def scope(plan: Plan) -> None:
    phase = [row.model_dump(mode="json") for row in plan.ordered[:24]]
    if (
        plan.sha256 != PLAN_SHA
        or digest(_json_line(phase)) != PHASE_SHA
        or plan.proposed_phase_caps_usd["A"] != CAP
        or plan.historical_request_reserve_usd != Decimal("0.309068")
    ):
        raise PackError("Run approval is restricted to the exact frozen Phase A.")


def controls_digest(rows: tuple[Generation, ...]) -> str:
    return digest(_json_line([row.model_dump(mode="json") for row in rows]))


def expected_route(plan: Plan) -> RouteEvidence:
    return RouteEvidence(
        endpoint=plan.settings.endpoint,
        model=plan.route.model,
        upstream=plan.route.upstream_model,
        provider=plan.route.provider_slug,
        context_tokens=plan.route.context_tokens,
        provider_completion_limit=plan.route.endpoint_completion_limit,
        prices=plan.route.pricing_usd_per_token,
    )


def matched_billing(before: Billing, after: Billing, expected: Decimal) -> bool:
    return (
        before.key_limit_usd == after.key_limit_usd
        and before.key_byok_usage_usd == after.key_byok_usage_usd
        and before.account_credits_usd == after.account_credits_usd
        and after.key_usage_usd - before.key_usage_usd == expected
        and after.account_usage_usd - before.account_usage_usd == expected
        and before.key_remaining_usd - after.key_remaining_usd == expected
    )


def verify_preflight(plan: Plan, evidence: Preflight, *, prior: Decimal = Decimal(0)) -> None:
    route = expected_route(plan)
    if (
        evidence.plan_sha256 != plan.sha256
        or evidence.scope_sha256 != PHASE_SHA
        or evidence.approval_packet_sha256 != PACKET_SHA
        or evidence.route != route
        or evidence.route_sha256 != digest(encode(route))
        or len({row.meter.generation for row in evidence.controls}) != 3
        or len(evidence.controls) != 3
        or (
            evidence.source == "openrouter_model_episode"
            and controls_digest(evidence.controls) != CONTROLS_SHA
        )
        or evidence.before != evidence.after
        or evidence.reserve_per_request_usd != historical_reserve(plan.route, plan.settings)
        or evidence.maximum_inference_usd != CAP
        or not 0 <= prior < CAP
        or evidence.after.key_remaining_usd < CAP - prior
        or evidence.after.credit_remaining < CAP - prior
        or evidence.after.key_usage_usd + evidence.after.key_remaining_usd
        > evidence.after.key_limit_usd
    ):
        raise CollectionBlocked("phase_a_route_receipts_or_credit_preflight_unverified")


class LiveClient(Client):
    """Only the Phase A collector uses POST. Other methods are read-only."""

    source: Source = "openrouter_model_episode"

    def billing(self) -> Billing:
        key = self._request("/key").get("data")
        if (
            not isinstance(key, dict)
            or key.get("is_management_key") is not False
            or "limit_reset" not in key
            or key["limit_reset"] is not None
            or key.get("include_byok_in_limit") is not False
        ):
            raise CollectionBlocked("ordinary_no_reset_inference_key_required")
        credits = self._request("/credits").get("data")
        if not isinstance(credits, dict):
            raise CollectionBlocked("prepaid_credit_balance_unverified")
        return Billing(
            key_limit_usd=money(key.get("limit")),
            key_usage_usd=money(key.get("usage")),
            key_remaining_usd=money(key.get("limit_remaining")),
            key_byok_usage_usd=money(key.get("byok_usage")),
            account_credits_usd=money(credits.get("total_credits")),
            account_usage_usd=money(credits.get("total_usage")),
        )

    def route(self, plan: Plan) -> RouteEvidence:
        model = self._request(f"/models/{plan.route.model}/endpoints", authenticated=False).get(
            "data"
        )
        zdr = self._request("/endpoints/zdr", authenticated=False).get("data")
        data = model.get("endpoints") if isinstance(model, dict) else None
        if not isinstance(model, dict) or model.get("id") != plan.route.model:
            raise CollectionBlocked("model_catalog_identity_unverified")
        if not isinstance(data, list) or not isinstance(zdr, list):
            raise CollectionBlocked("pinned_catalog_unavailable")
        rows = [
            row
            for row in data
            if isinstance(row, dict) and row.get("tag") == plan.route.provider_slug
        ]
        allowed = [
            row
            for row in zdr
            if isinstance(row, dict)
            and row.get("tag") == plan.route.provider_slug
            and row.get("model_id") == plan.route.model
            and row.get("name") == f"Wafer | {plan.route.upstream_model}"
        ]
        if len(rows) != 1 or len(allowed) != 1:
            raise CollectionBlocked("pinned_zdr_route_unavailable")
        row = rows[0]
        prices = row.get("pricing")
        parameters = row.get("supported_parameters")
        required = {
            "temperature",
            "top_p",
            "max_tokens",
            "reasoning",
            "response_format",
            "structured_outputs",
        }
        if (
            row.get("name") != f"Wafer | {plan.route.upstream_model}"
            or row.get("provider_name") != "Wafer"
            or row.get("status") != 0
            or tokens(row.get("context_length")) != plan.route.context_tokens
            or tokens(row.get("max_completion_tokens")) != plan.route.endpoint_completion_limit
            or not isinstance(parameters, list)
            or not required.issubset(parameters)
            or not isinstance(prices, dict)
            or any(
                money(prices.get(k)) != Decimal(v)
                for k, v in plan.route.pricing_usd_per_token.items()
            )
            or any(
                money(v) != 0
                for k, v in prices.items()
                if k not in plan.route.pricing_usd_per_token
            )
        ):
            raise CollectionBlocked("pinned_route_or_billable_categories_changed")
        return expected_route(plan)

    def complete(self, body: bytes) -> dict[str, object]:
        if not 0 < len(body) <= 524288:
            raise CollectionBlocked("request_body_exceeds_frozen_byte_limit")
        return self._request("/chat/completions", body=body)

    def lookups(self, generation_id: str) -> tuple[LookupEvent, ...]:
        if not fullmatch(r"gen-[A-Za-z0-9_-]{1,120}", generation_id):
            raise CollectionBlocked("invalid_generation_identity")
        path = "/generation?" + urlencode({"id": generation_id})
        started = monotonic()
        events = []
        for delay in (*SETTLEMENT_BACKOFF_SECONDS, None):
            elapsed = int((monotonic() - started) * 1000)
            try:
                receipt = generation_from(self._request(path))
                events.append(LookupEvent(outcome="receipt", receipt=receipt, elapsed_ms=elapsed))
                break
            except CollectionBlocked as exc:
                detail = exc.evidence if isinstance(exc, ProviderHTTPFailure) else None
                retry = bool(detail and detail.get("status") in (404, 429)) or str(exc) in (
                    "provider_timeout",
                    "provider_io_error",
                )
                events.append(
                    LookupEvent(
                        outcome="pending" if retry else "error",
                        reason=str(exc),
                        detail=detail,
                        elapsed_ms=elapsed,
                    )
                )
                if not retry or delay is None:
                    break
                seconds = detail.get("retry_after_seconds") if detail else None
                date = detail.get("retry_after_utc") if detail else None
                if isinstance(date, str):
                    seconds = max(
                        0,
                        int((datetime.fromisoformat(date) - datetime.now(UTC)).total_seconds()) + 1,
                    )
                pause = max(delay, seconds if isinstance(seconds, int) else 0)
                if monotonic() - started + pause >= SETTLEMENT_RETRY_WINDOW_SECONDS:
                    break
                sleep(pause)
                if monotonic() - started >= SETTLEMENT_RETRY_WINDOW_SECONDS:
                    break
        return tuple(events)


def preflight(plan: Plan, client: LiveClient, *, prior: Decimal = Decimal(0)) -> Preflight:
    scope(plan)
    if digest(_read(PACKET)) != PACKET_SHA:
        raise PackError("M17.1 approval packet differs from the authorised bytes.")
    route = client.route(plan)
    before = client.billing()
    sleep(5)
    controls = historical_controls(HISTORICAL)
    received = []
    for original in controls:
        events = client.lookups(original.meter.generation)
        receipt = events[-1].receipt if events else None
        if receipt != original:
            raise CollectionBlocked("retained_historical_control_receipt_disagrees_or_missing")
        received.append(receipt)
    after = client.billing()
    result = Preflight(
        source=client.source,
        plan_sha256=plan.sha256,
        checked_at=datetime.now(UTC),
        route=route,
        route_sha256=digest(encode(route)),
        controls=tuple(received),
        before=before,
        after=after,
        reserve_per_request_usd=plan.historical_request_reserve_usd,
    )
    verify_preflight(plan, result, prior=prior)
    return result
