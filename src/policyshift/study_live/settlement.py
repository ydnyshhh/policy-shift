"""Verify OpenRouter routing, usage and independently billed generation records."""

import json
from decimal import Decimal
from pathlib import Path
from re import fullmatch
from time import monotonic, sleep
from urllib.parse import urlencode

from pydantic import JsonValue

from policyshift.core import Contract, unique_json_keys
from policyshift.dataset import _read
from policyshift.smoke import kimi
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import (
    MICROS,
    REQUEST_RESERVE_USD,
    OpenRouter,
    ProviderHTTPFailure,
    Usage,
    money,
    tokens,
    usage_from,
)
from policyshift.study.plan import Plan

CAP = Decimal(12)
SETTLEMENT_RETRY_WINDOW_SECONDS = 120
SETTLEMENT_BACKOFF_SECONDS = (1, 2, 4, 8, 15, 30, 30, 30)


class Meter(Contract):
    generation: str
    prompt: int
    completion: int
    cost_usd: Decimal


class Completion(Contract):
    model: str
    provider: str
    meter: Meter
    reasoning: int | None
    cached: int | None
    finish_reason: str | None
    content: str | None


class Generation(Contract):
    meter: Meter
    model: str
    provider: str
    is_byok: bool


class Preflight(Contract):
    key_usage_usd: Decimal
    key_byok_usage_usd: Decimal
    key_remaining_usd: Decimal
    historical_matches: tuple[Generation, ...]


class SettlementPending(CollectionBlocked):
    def __init__(self, generation_id: str, lookups: int, last_error: dict[str, JsonValue]) -> None:
        super().__init__("generation_settlement_unavailable")
        self.evidence: dict[str, JsonValue] = {
            **last_error,
            "generation_id": generation_id,
            "lookup_attempts": lookups,
            "lookup_retry_window_seconds": SETTLEMENT_RETRY_WINDOW_SECONDS,
        }


class Client(OpenRouter):
    def dispatch(self, plan: Plan, body: bytes) -> dict[str, object]:
        if not 0 < len(body) <= plan.settings.max_body_bytes:
            raise CollectionBlocked("request_body_exceeds_frozen_byte_limit")
        return self._request("/chat/completions", body=body)

    def generation(self, generation_id: str) -> Generation:
        """Poll one generation ID with GET only. A pending record keeps its original hold."""
        if not fullmatch(r"gen-[A-Za-z0-9_-]{1,120}", generation_id):
            raise CollectionBlocked("invalid_generation_identity")
        path = "/generation?" + urlencode({"id": generation_id})
        deadline = monotonic() + SETTLEMENT_RETRY_WINDOW_SECONDS
        lookups = 0
        last_error: dict[str, JsonValue] = {}
        for delay in (*SETTLEMENT_BACKOFF_SECONDS, None):
            lookups += 1
            try:
                return generation_from(self._request(path))
            except ProviderHTTPFailure as exc:
                if exc.evidence.get("status") not in (404, 429):
                    raise
                last_error = exc.evidence
            except CollectionBlocked as exc:
                if str(exc) not in ("provider_timeout", "provider_io_error"):
                    raise
                last_error = {"reason": str(exc)}
            retry_after = last_error.get("retry_after_seconds")
            if delay is None:
                break
            pause = max(delay, retry_after if type(retry_after) is int else 0)
            if monotonic() + pause >= deadline:
                break
            sleep(pause)
            if monotonic() >= deadline:
                break
        raise SettlementPending(generation_id, lookups, last_error)


def generation_from(envelope: dict[str, object]) -> Generation:
    data = envelope.get("data")
    if (
        not isinstance(data, dict)
        or data.get("model") != kimi.UPSTREAM_MODEL
        or data.get("provider_name") != kimi.PROVIDER
        or data.get("is_byok") is not False
        or not isinstance(generation_id := data.get("id"), str)
    ):
        raise CollectionBlocked("generation_route_or_identity_unverified")
    cost = money(data.get("total_cost"))
    if money(data.get("usage")) != cost:
        raise CollectionBlocked("generation_billed_usage_mismatch")
    return Generation(
        meter=Meter(
            generation=generation_id,
            prompt=tokens(data.get("native_tokens_prompt")),
            completion=tokens(data.get("native_tokens_completion")),
            cost_usd=cost,
        ),
        model=kimi.UPSTREAM_MODEL,
        provider=kimi.PROVIDER,
        is_byok=False,
    )


def _meter(usage: Usage) -> Meter:
    return Meter(
        generation=usage.generation,
        prompt=usage.prompt,
        completion=usage.completion,
        cost_usd=usage.cost_usd,
    )


def completion_from(response: dict[str, object]) -> Completion:
    usage = usage_from(response)
    picks = response.get("choices")
    choice = picks[0] if isinstance(picks, list) and len(picks) == 1 else None
    message = choice.get("message") if isinstance(choice, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
    if isinstance(message, dict) and (message.get("refusal") or message.get("tool_calls")):
        finish_reason = None
    return Completion(
        model=str(response["model"]),
        provider=str(response["provider"]),
        meter=_meter(usage),
        reasoning=usage.reasoning,
        cached=usage.cached,
        finish_reason=finish_reason if isinstance(finish_reason, str) else None,
        content=content if isinstance(content, str) else None,
    )


def validate_settlement(expected: Meter, observed: Generation) -> None:
    if (
        expected != observed.meter
        or observed.model != kimi.UPSTREAM_MODEL
        or observed.provider != kimi.PROVIDER
        or observed.is_byok
    ):
        raise CollectionBlocked("response_and_generation_settlement_disagree")


def check_preflight(plan: Plan, client: Client, historical: Path) -> Preflight:
    if plan.budget.historical_reserve_per_request_usd_micros != int(
        REQUEST_RESERVE_USD * MICROS
    ) or plan.budget.proposed_commissioning_cap_usd_micros != int(CAP * MICROS):
        raise CollectionBlocked("plan_budget_does_not_match_approved_reservation")
    client.verify_route(structured_outputs=True)
    rows = [
        row
        for line in _read(historical).splitlines()
        if (row := json.loads(line, object_pairs_hook=unique_json_keys)).get("event")
        == "usage_observed"
    ][-3:]
    if len(rows) != 3 or len({row["generation_id"] for row in rows}) != 3:
        raise CollectionBlocked("historical_settlement_controls_missing")
    matches = []
    for row in rows:
        recorded = Meter(
            generation=row["generation_id"],
            prompt=tokens(row["input_tokens"]),
            completion=tokens(row["completion_tokens"]),
            cost_usd=money(row["cost_usd"]),
        )
        matched = client.generation(recorded.generation)
        validate_settlement(recorded, matched)
        matches.append(matched)
    usage, byok, remaining = client.key_usage()
    if remaining < REQUEST_RESERVE_USD:
        raise CollectionBlocked("key_cannot_cover_first_reservation")
    return Preflight(
        key_usage_usd=usage,
        key_byok_usage_usd=byok,
        key_remaining_usd=remaining,
        historical_matches=tuple(matches),
    )
