"""OpenRouter transport and metering for the fixed Kimi K3 route."""

from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from json import loads
from re import fullmatch
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import JsonValue

from policyshift.core import unique_json_keys
from policyshift.smoke import kimi
from policyshift.smoke.collector import TIMEOUT_SECONDS, CollectionBlocked

BASE_URL = "https://openrouter.ai/api/v1"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ERROR_BYTES = 16 * 1024
MICROS = Decimal(1_000_000)
PROMPT_PRICE = Decimal(str(kimi.PROMPT_USD_PER_MILLION))
COMPLETION_PRICE = Decimal(str(kimi.COMPLETION_USD_PER_MILLION))
CACHE_PRICE = Decimal("0.13")


def cost_ceiling(prompt: int, completion: int) -> Decimal:
    micros = (prompt * PROMPT_PRICE + completion * COMPLETION_PRICE).to_integral_value(
        rounding=ROUND_CEILING
    )
    return micros / MICROS


REQUEST_RESERVE_USD = cost_ceiling(kimi.CONTEXT_TOKENS, kimi.COMPLETION_TOKENS)
CAP_USD = Decimal(kimi.PROPOSED_CAP_MICROS) / MICROS


def money(value: object) -> Decimal:
    if type(value) not in (int, float, Decimal, str):
        raise CollectionBlocked("missing_price_or_charge")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise CollectionBlocked("invalid_price_or_charge") from None
    if not amount.is_finite() or amount < 0:
        raise CollectionBlocked("invalid_price_or_charge")
    return amount


def tokens(value: object) -> int:
    if type(value) is not int or value < 0:
        raise CollectionBlocked("invalid_provider_token_count")
    return value


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


class ProviderHTTPFailure(CollectionBlocked):
    def __init__(self, status: int, evidence: dict[str, JsonValue]) -> None:
        super().__init__(f"openrouter_http_{status}")
        self.evidence = evidence


def _http_failure(error: HTTPError) -> ProviderHTTPFailure:
    evidence: dict[str, JsonValue] = {"status": error.code}
    try:
        if error.code in (402, 429):
            headers = error.headers
            retry = headers.get("Retry-After", "")
            if isinstance(retry, str) and fullmatch(r"[0-9]{1,9}", retry):
                evidence["retry_after_seconds"] = int(retry)
            elif isinstance(retry, str) and len(retry) < 64:
                try:
                    when = parsedate_to_datetime(retry)
                    if when.tzinfo is not None:
                        evidence["retry_after_utc"] = when.astimezone(UTC).isoformat()
                except (ValueError, OverflowError):
                    pass
            reset = headers.get("X-RateLimit-Reset", "")
            if isinstance(reset, str) and fullmatch(r"[0-9]{13}", reset):
                evidence["rate_limit_reset_epoch_ms"] = int(reset)
            request_id = headers.get("X-Request-ID", "")
            if isinstance(request_id, str) and fullmatch(
                r"req-[0-9]{8,16}-[A-Za-z0-9_-]{1,80}", request_id
            ):
                evidence["request_id"] = request_id
            body = error.read(MAX_ERROR_BYTES + 1)
            if len(body) <= MAX_ERROR_BYTES:
                payload = loads(body, object_pairs_hook=unique_json_keys)
                detail = payload.get("error") if isinstance(payload, dict) else None
                metadata = detail.get("metadata") if isinstance(detail, dict) else None
                if isinstance(metadata, dict):
                    source = metadata.get("limit_source")
                    if source in (
                        "openrouter_free_tier_per_minute",
                        "openrouter_free_tier_daily",
                        "upstream_provider_shared_pool",
                        "openrouter_in_flight_budget",
                        "openrouter_key_limit",
                        "openrouter_credits",
                    ):
                        evidence["limit_source"] = source
                    if metadata.get("provider_name") == kimi.PROVIDER:
                        evidence["provider_name"] = kimi.PROVIDER
    except (HTTPException, OSError, ValueError, RecursionError):
        pass
    finally:
        error.close()
    return ProviderHTTPFailure(error.code, evidence)


class OpenRouter:
    def __init__(self, key: str) -> None:
        if not key or any(char.isspace() for char in key):
            raise CollectionBlocked("missing_or_invalid_openrouter_key")
        self._key = key
        self._opener = build_opener(NoRedirects())

    def _request(
        self, path: str, *, body: bytes | None = None, authenticated: bool = True
    ) -> dict[str, object]:
        headers = {"Accept": "application/json"}
        if authenticated:
            headers["Authorization"] = f"Bearer {self._key}"
        if body is not None:
            headers.update({"Content-Type": "application/json", "X-OpenRouter-Metadata": "enabled"})
        request = Request(BASE_URL + path, data=body, headers=headers)
        result: Future[dict[str, object]] = Future()

        def receive() -> None:
            try:
                with self._opener.open(request, timeout=TIMEOUT_SECONDS) as stream:
                    wire = stream.read(MAX_RESPONSE_BYTES + 1)
                if len(wire) > MAX_RESPONSE_BYTES:
                    raise CollectionBlocked("provider_response_too_large")
                payload = loads(wire, parse_float=Decimal, object_pairs_hook=unique_json_keys)
                if not isinstance(payload, dict):
                    raise CollectionBlocked("invalid_provider_envelope")
                result.set_result(payload)
            except HTTPError as exc:
                result.set_exception(_http_failure(exc))
            except TimeoutError:
                result.set_exception(CollectionBlocked("provider_timeout"))
            except (OSError, HTTPException, URLError, ValueError, RecursionError) as exc:
                reason = str(exc) if isinstance(exc, CollectionBlocked) else "provider_io_error"
                result.set_exception(CollectionBlocked(reason))

        Thread(target=receive, daemon=True).start()
        try:
            return result.result(timeout=TIMEOUT_SECONDS)
        except TimeoutError:
            raise CollectionBlocked("provider_timeout") from None

    def key_usage(self) -> tuple[Decimal, Decimal, Decimal]:
        data = self._request("/key").get("data")
        if not isinstance(data, dict) or data.get("is_management_key") is not False:
            raise CollectionBlocked("inference_key_unverified")
        return (
            money(data.get("usage")),
            money(data.get("byok_usage")),
            money(data.get("limit_remaining")),
        )

    def verify_route(self, *, structured_outputs: bool = False) -> None:
        model_data = self._request(f"/models/{kimi.MODEL}/endpoints", authenticated=False).get(
            "data"
        )
        zdr = self._request("/endpoints/zdr", authenticated=False).get("data")
        endpoints = model_data.get("endpoints") if isinstance(model_data, dict) else None
        if not isinstance(endpoints, list) or not isinstance(zdr, list):
            raise CollectionBlocked("route_catalog_unverified")
        matches = [
            row
            for row in endpoints
            if isinstance(row, dict) and row.get("tag") == kimi.PROVIDER_SLUG
        ]
        if len(matches) != 1 or not any(
            isinstance(row, dict)
            and row.get("tag") == kimi.PROVIDER_SLUG
            and row.get("model_id") == kimi.MODEL
            for row in zdr
        ):
            raise CollectionBlocked("pinned_zdr_route_unavailable")
        route = matches[0]
        price = route.get("pricing")
        parameters = route.get("supported_parameters")
        required = {"max_tokens", "temperature", "top_p", "reasoning", "response_format"}
        if structured_outputs:
            required.add("structured_outputs")
        if (
            route.get("name") != f"{kimi.PROVIDER} | {kimi.UPSTREAM_MODEL}"
            or route.get("status") != 0
            or route.get("context_length") != kimi.CONTEXT_TOKENS
            or tokens(route.get("max_completion_tokens")) < kimi.COMPLETION_TOKENS
            or not isinstance(parameters, list)
            or not required.issubset(parameters)
            or not isinstance(price, dict)
            or money(price.get("prompt")) * MICROS != PROMPT_PRICE
            or money(price.get("completion")) * MICROS != COMPLETION_PRICE
            or money(price.get("input_cache_read")) * MICROS != CACHE_PRICE
            or any(
                money(price[field]) != 0
                for field in ("request", "input_cache_write", "internal_reasoning")
                if price.get(field) is not None
            )
        ):
            raise CollectionBlocked("pinned_route_settings_or_prices_changed")

    def send(self, body: bytes) -> dict[str, object]:
        if not 0 < len(body) <= kimi.MAX_BODY_BYTES:
            raise CollectionBlocked("request_body_exceeds_byte_limit")
        return self._request("/chat/completions", body=body)


@dataclass(frozen=True)
class Usage:
    generation: str
    prompt: int
    completion: int
    cost_usd: Decimal
    reasoning: int | None
    cached: int | None


def usage_from(response: dict[str, object]) -> Usage:
    generation = response.get("id")
    usage = response.get("usage")
    metadata = response.get("openrouter_metadata")
    if (
        response.get("model") not in (kimi.MODEL, kimi.UPSTREAM_MODEL)
        or response.get("provider") not in (kimi.PROVIDER, kimi.PROVIDER_SLUG)
        or not isinstance(generation, str)
        or not fullmatch(r"gen-[A-Za-z0-9_-]{1,120}", generation)
        or not isinstance(usage, dict)
    ):
        raise CollectionBlocked("unverified_provider_model_or_usage")
    byok = usage.get("is_byok")
    if isinstance(metadata, dict):
        if metadata.get("is_byok") is True or metadata.get("attempt", 1) != 1:
            raise CollectionBlocked("unexpected_byok_or_routing_retry")
        if metadata.get("is_byok") is False and byok is None:
            byok = False
    if byok is not False:
        raise CollectionBlocked("unexpected_or_unverified_byok")
    prompt = tokens(usage.get("prompt_tokens"))
    completion = tokens(usage.get("completion_tokens"))
    cost = money(usage.get("cost"))
    if (
        not 0 < prompt <= kimi.CONTEXT_TOKENS
        or completion > kimi.COMPLETION_TOKENS
        or tokens(usage.get("total_tokens")) != prompt + completion
        or cost > cost_ceiling(prompt, completion)
    ):
        raise CollectionBlocked("charge_or_usage_exceeds_request_bounds")
    details = usage.get("completion_tokens_details")
    prompt_details = usage.get("prompt_tokens_details")
    raw_reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    raw_cached = prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None
    reasoning = None if raw_reasoning is None else tokens(raw_reasoning)
    cached = None if raw_cached is None else tokens(raw_cached)
    if (reasoning is not None and reasoning > completion) or (
        cached is not None and cached > prompt
    ):
        raise CollectionBlocked("invalid_provider_usage_breakdown")
    return Usage(generation, prompt, completion, cost, reasoning, cached)
