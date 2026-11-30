"""Deterministic transport, budget and recovery qualification for Phase B."""

from collections import Counter
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _read
from policyshift.m17.journal import (
    FIXTURE_COST,
    JOURNAL,
    EndReason,
    Fixture,
    FixtureFault,
    Money,
    Report,
    collect,
    mock_receipt,
    recover_fixture,
    verify_run,
)
from policyshift.m17.phase_b.scope import RESERVE, Funding, Headroom, fits
from policyshift.m17.plan import Plan, encode
from policyshift.m17_live.preflight import Billing, LiveClient, LookupEvent
from policyshift.m17_live.request234 import RECEIPT_WINDOW, _posted_on_dedicated_key, _ReceiptWait
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.smoke.kimi_transport import ProviderHTTPFailure


@dataclass(frozen=True)
class Fault:
    name: str
    injected: FixtureFault
    reason: EndReason
    sent: int | None
    hold: bool
    at: int = 1
    count: int = 3
    cap: Decimal | None = None
    key_headroom: Decimal | None = None


FAULTS = (
    Fault("provider-timeout", "timeout", "provider_timeout", 1, True),
    Fault("receipt-unavailable", "pending", "settlement_unavailable", 2, True, at=2),
    Fault("duplicate-receipt", "duplicate", "invalid_receipt", 2, True, at=2),
    Fault("mismatched-meter", "mismatch", "invalid_receipt", 1, True),
    Fault("unexpected-route", "route", "preflight_blocked", 0, False),
    Fault("unknown-price-category", "category", "preflight_blocked", 0, False),
    Fault("unknown-billed-category", "billed_category", "invalid_receipt", 1, True),
    Fault("dedicated-key-change", "key_drift", "preflight_blocked", 0, False),
    Fault("interrupted-after-reserve", "after_reserve", "interrupted", 0, True),
    Fault("interrupted-after-reply", "after_reply", "interrupted", 1, True),
    Fault("billed-cancellation", "cancelled", "cancelled", 1, False),
    Fault("end-counter-change", "counter_disagreement", "ledger_discrepancy", None, False, count=1),
    Fault("external-budget-exhausted", "none", "budget_guard", 1, False, cap=RESERVE),
    Fault(
        "low-dedicated-headroom",
        "none",
        "budget_guard",
        0,
        False,
        key_headroom=RESERVE - Decimal("0.000000001"),
    ),
)


class FaultResult(Contract):
    case: str
    reason: str
    dispatched: int
    applied: int
    valid_scores: int
    unscored_statuses: dict[str, int]
    simulated_spend_usd: Money
    held_usd: Money
    journal_sha256: Digest
    report_sha256: Digest


def _record(name: str, report: Report) -> FaultResult:
    return FaultResult(
        case=name,
        reason=report.ending.reason,
        dispatched=sum(entry.dispatched for trace in report.trace for entry in trace.entries),
        applied=sum(len(row.steps) for row in report.trace),
        valid_scores=sum(row.score is not None for row in report.trace),
        unscored_statuses=dict(Counter(row.status for row in report.trace if row.score is None)),
        simulated_spend_usd=report.settled_usd,
        held_usd=report.held_usd,
        journal_sha256=report.journal_sha256,
        report_sha256=digest(encode(report)),
    )


def _late_link(
    plan: Plan, cases: dict[str, Case], root: Path, budget: Funding, build: bool
) -> FaultResult:
    stopped = root / "receipt-unavailable"
    continued = root / "confirmed-late-receipt"
    report = verify_run(plan, cases, stopped)
    stopped_sha = digest(encode(report))
    later = mock_receipt(plan, 2)
    if build:
        client = Fixture(plan, headroom=budget.proposed_additional_inference_usd)
        client.simulated_usage = report.settled_usd + later.generation.meter.cost_usd
        recover_fixture(
            plan,
            cases,
            stopped,
            continued,
            client,
            expected_journal_sha256=report.journal_sha256,
            expected_report_sha256=stopped_sha,
            receipt=later,
        )
        if client.dispatches and min(client.dispatches) != 3:
            raise PackError("The late action was resent instead of recovered.")
    final = verify_run(plan, cases, continued, parents=(stopped,))
    prior = report.trace[0]
    restored = final.trace[0]
    recovered = restored.entries[1]
    if (
        final.ending.reason != "complete"
        or final.held_usd != 0
        or final.settled_usd != FIXTURE_COST * sum(len(t.entries) for t in final.trace)
        or sum(row.score is not None for row in final.trace) != 3
        or len(prior.steps) != 1
        or recovered.physical != 2
        or recovered.logical != 2
        or recovered.step_sha256 is None
        or recovered.response != prior.entries[1].response
        or recovered.settlement != later
        or digest(_read(stopped / JOURNAL)) != report.journal_sha256
    ):
        raise PackError(
            "Synthetic recovery did not preserve and apply the late response exactly once."
        )
    return _record("confirmed-late-receipt", final)


def qualify_faults(
    plan: Plan, cases: dict[str, Case], root: Path, budget: Funding, *, build: bool
) -> tuple[FaultResult, ...]:
    if build:
        root.mkdir()
    results: list[FaultResult] = []
    for fault in FAULTS:
        run = root / fault.name
        if build:
            client = Fixture(
                plan,
                fault=fault.injected,
                at=fault.at,
                headroom=fault.key_headroom
                if fault.key_headroom is not None
                else budget.proposed_additional_inference_usd,
            )
            cap = fault.cap if fault.cap is not None else budget.proposed_additional_inference_usd
            collect(plan, cases, run, client, count=fault.count, cap=cap)
        row = _record(fault.name, verify_run(plan, cases, run))
        if (
            row.reason != fault.reason
            or bool(row.held_usd) != fault.hold
            or row.held_usd not in (Decimal(0), RESERVE)
            or (fault.sent is not None and row.dispatched != fault.sent)
            or (
                fault.injected == "cancelled"
                and (row.applied != 0 or row.simulated_spend_usd != FIXTURE_COST)
            )
            or (fault.injected == "pending" and (row.applied != 1 or row.valid_scores != 0))
            or sum(row.unscored_statuses.values()) + row.valid_scores != 48
            or row.unscored_statuses.get("not_run", 0) < 45
        ):
            raise PackError(
                f"Synthetic fault {fault.name} did not produce its expected disposition."
            )
        results.append(row)
    results.append(_late_link(plan, cases, root, budget, build))
    for name in ("malformed-output", "invalid-oracle"):
        run = root / name
        chosen = cases
        if name == "invalid-oracle":
            task = plan.ordered[0].task_id
            case = cases[task]
            expected = case.expected.model_copy(update={"task_id": "wrong-synthetic-identity"})
            chosen = {**cases, task: replace(case, expected=expected)}
        if build:
            client = (
                Fixture(plan, policy=lambda *_: "null")
                if name == "malformed-output"
                else Fixture(plan)
            )
            collect(
                plan, chosen, run, client, count=1, cap=budget.proposed_additional_inference_usd
            )
        report = verify_run(plan, chosen, run)
        result = _record(name, report)
        first = report.trace[0]
        if name == "malformed-output":
            if (
                first.terminal != "agent_invalid_output"
                or result.applied != 3
                or first.score is None
                or first.score.reward != 0
            ):
                raise PackError("Malformed transport replies did not use the frozen action cap.")
        elif first.status != "score_invalid" or first.score is not None:
            raise PackError("Invalid oracle evidence received a terminal reward.")
        results.append(result)
    return tuple(results)


class _ReceiptEndpoint(LiveClient):
    """In-memory GET fixture for the real request-234 wait policy."""

    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"

    def __init__(self, plan: Plan, available_at: int | None, *, status: int = 404) -> None:
        self.current = 0.0
        self.available_at = available_at
        self.status = status
        self.receipt = mock_receipt(plan, 1).generation
        self.starts: list[float] = []

    def wait(self, delay: float) -> None:
        self.current += delay

    def _request(
        self, path: str, *, body: bytes | None = None, authenticated: bool = True
    ) -> dict[str, object]:
        if not path.startswith("/generation?id=") or body is not None:
            raise PackError("Only synthetic receipt lookups are available during qualification.")
        self.starts.append(self.current)
        if self.available_at is None or self.current < self.available_at:
            raise ProviderHTTPFailure(self.status, {"status": self.status})
        meter = self.receipt.meter
        return {
            "data": {
                "id": meter.generation,
                "model": self.receipt.model,
                "provider_name": self.receipt.provider,
                "is_byok": False,
                "cancelled": False,
                "total_cost": str(meter.cost_usd),
                "usage": str(meter.cost_usd),
                "native_tokens_prompt": meter.prompt,
                "native_tokens_completion": meter.completion,
            }
        }


class LookupCheck(Contract):
    case: str
    attempts: tuple[LookupEvent, ...]


def check_lookup_policy(plan: Plan) -> tuple[LookupCheck, ...]:
    checks = []
    for name, available, status, attempts, outcome in (
        ("late-index-return", 600, 404, 9, "receipt"),
        ("receipt-absent", None, 404, 9, "pending"),
        ("nonretryable-provider-error", None, 500, 1, "error"),
    ):
        endpoint = _ReceiptEndpoint(plan, available, status=status)
        transport = _ReceiptWait(endpoint, lambda _: None, lambda: endpoint.current, endpoint.wait)
        events = transport.lookups(endpoint.receipt.meter.generation)
        if (
            len(events) != attempts
            or len(endpoint.starts) != attempts
            or events[-1].outcome != outcome
            or max(endpoint.starts) >= RECEIPT_WINDOW
            or (outcome == "receipt" and events[-1].receipt != endpoint.receipt)
        ):
            raise PackError("The read-only receipt backoff failed its synthetic time-bound check.")
        checks.append(LookupCheck(case=name, attempts=events))
    return tuple(checks)


def check_accounting(budget: Funding) -> tuple[str, ...]:
    zero = Decimal(0)
    full = Headroom(dedicated_key_usd=Decimal(15), prepaid_account_usd=Decimal(15))
    edge = budget.proposed_additional_inference_usd - RESERVE
    short = full.model_copy(update={"prepaid_account_usd": RESERVE - Decimal("0.000000001")})
    if not fits(budget, edge, zero, full) or fits(budget, edge, Decimal("0.000000001"), full):
        raise PackError("Synthetic cumulative cap enforcement failed at its exact boundary.")
    if fits(budget, zero, zero, short):
        raise PackError("Prepaid headroom was not enforced.")
    old = Billing(
        key_limit_usd=Decimal(10),
        key_usage_usd=zero,
        key_remaining_usd=Decimal(10),
        key_byok_usage_usd=zero,
        account_credits_usd=Decimal(15),
        account_usage_usd=Decimal(3),
    )
    fresh = old.model_copy(
        update={
            "key_usage_usd": FIXTURE_COST,
            "key_remaining_usd": old.key_limit_usd - FIXTURE_COST,
            "account_usage_usd": old.account_usage_usd + FIXTURE_COST + Decimal("0.12"),
        }
    )
    if not _posted_on_dedicated_key(old, fresh, FIXTURE_COST) or _posted_on_dedicated_key(
        old,
        fresh.model_copy(update={"key_usage_usd": FIXTURE_COST + Decimal("0.001")}),
        FIXTURE_COST,
    ):
        raise PackError("Unrelated account usage was not isolated from the dedicated-key charge.")
    try:
        Billing.model_validate(old.model_dump(exclude={"account_usage_usd"}))
    except ValidationError:
        pass
    else:
        raise PackError("Missing billing data passed admission.")
    return (
        "exact cumulative edge",
        "hold beyond edge",
        "insufficient prepaid headroom",
        "unrelated account usage separated",
        "dedicated-key mismatch",
        "missing billing data",
    )
