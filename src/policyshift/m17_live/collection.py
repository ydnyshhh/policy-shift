"""Durable initial collection, followed by independent read-only replay."""

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import Protocol

from policyshift.core import Contract, JsonValue, sha256_json
from policyshift.dataset import Digest, PackError, _read
from policyshift.m17.journal import (
    JOURNAL,
    Driver,
    End,
    Entry,
    Money,
    Receipt,
    Trace,
    _db,
    _meta,
    _save,
    _summarize,
    _with_receipt,
)
from policyshift.m17.plan import Assignment, Plan, encode
from policyshift.m17_live.preflight import (
    CAP,
    MAX_REQUESTS,
    Billing,
    LookupEvent,
    Preflight,
    Source,
    matched_billing,
    scope,
    verify_preflight,
)
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import ProviderHTTPFailure, cost_ceiling
from policyshift.study.wire import InputLimit
from policyshift.study_live.settlement import (
    Completion,
    Generation,
    completion_from,
    validate_settlement,
)


class Transport(Protocol):
    source: Source

    def complete(self, body: bytes) -> dict[str, object]: ...
    def lookups(self, generation_id: str) -> tuple[LookupEvent, ...]: ...
    def billing(self) -> Billing: ...


class Turn(Entry):
    dispatch_start_ms: int | None = None
    response_latency_ms: int | None = None
    settlement_lookups: tuple[LookupEvent, ...] = ()
    billing_samples: tuple[Billing, ...] = ()
    failure: str | None = None
    failure_detail: dict[str, JsonValue] | None = None


class Launch(Contract):
    source: Source
    preflight: Preflight
    preflight_sha256: Digest
    run_id: Digest


class Ending(Contract):
    reason: str
    assignment_id: Digest | None


class Report(Contract):
    schema_version: str = "m17-phase-a-replay-1"
    review_status: str = "review_pending"
    source: Source
    plan_sha256: Digest
    journal_sha256: Digest
    preflight_sha256: Digest
    ending: Ending
    physical_reservations: int
    dispatch_markers: int
    logical_actions: int
    settled_usd: Money
    held_usd: Money
    last_account_reconciled_usd: Money
    account_reconciled: bool
    trace: tuple[Trace, ...]


def request_record(
    plan: Plan, run: Launch, row: Assignment, worker: Driver, seq: int, body: bytes
) -> Turn:
    return Turn(
        physical=seq,
        logical=len(worker.steps) + 1,
        assignment_id=row.assignment_id,
        request_id=sha256_json([run.run_id, seq]),
        request_sha256=digest(body),
        request_bytes=len(body),
        reserve_usd=plan.historical_request_reserve_usd,
    )


def _fits(plan: Plan, before: Billing, billed: Decimal) -> bool:
    return billed + plan.historical_request_reserve_usd <= min(
        CAP, before.credit_remaining, before.key_remaining_usd
    )


def _settlement(plan: Plan, reply: Completion, receipt: Generation, seen: set[str]) -> None:
    meter = reply.meter
    validate_settlement(meter, receipt)
    if (
        reply.model not in (plan.route.model, plan.route.upstream_model)
        or reply.provider not in ("Wafer", plan.route.provider_slug)
        or meter.generation in seen
        or not 0 < meter.prompt <= plan.route.context_tokens
        or not 0 <= meter.completion <= plan.settings.max_completion_tokens
        or not 0
        <= meter.cost_usd
        <= min(plan.historical_request_reserve_usd, cost_ceiling(meter.prompt, meter.completion))
        or (reply.cached is not None and not 0 <= reply.cached <= meter.prompt)
        or (reply.reasoning is not None and not 0 <= reply.reasoning <= meter.completion)
    ):
        raise CollectionBlocked("receipt_route_generation_or_meter_unverified")


Clock = Callable[[], float]
Pause = Callable[[float], None]


def _turn(
    db: sqlite3.Connection,
    plan: Plan,
    client: Transport,
    run: Launch,
    current: Driver,
    item: Turn,
    body: bytes,
    billed: Decimal,
    seen: set[str],
    clock: Clock,
    pause: Pause,
    epoch: float,
    previous_start: float | None,
) -> tuple[Turn, float]:
    _save(db, item, reserve=True)
    if previous_start is not None:
        pause(max(0, previous_start + plan.settings.minimum_start_interval_seconds - clock()))
    start = clock()
    item = item.model_copy(
        update={"dispatched": True, "dispatch_start_ms": int((start - epoch) * 1000)}
    )
    _save(db, item)
    try:
        response = completion_from(client.complete(body))
        item = item.model_copy(
            update={
                "response": response,
                "response_latency_ms": int((clock() - start) * 1000),
            }
        )
        _save(db, item)
        if response.meter.generation in seen:
            raise CollectionBlocked("duplicate_generation_identity")
        lookups = client.lookups(response.meter.generation)
        item = item.model_copy(update={"settlement_lookups": lookups})
        _save(db, item)
        receipt = lookups[-1].receipt if lookups else None
        if receipt is None:
            raise CollectionBlocked("generation_settlement_unavailable")
        _settlement(plan, response, receipt, seen)
        applied = _with_receipt(current, item, Receipt(generation=receipt))
        assert isinstance(applied, Turn)
        item = applied
        _save(db, item)
        seen.add(receipt.meter.generation)
        billed += receipt.meter.cost_usd
        for delay in (0, 1, 2, 4, 8, 15, 30, 30):
            pause(delay)
            sample = client.billing()
            item = item.model_copy(update={"billing_samples": (*item.billing_samples, sample)})
            _save(db, item)
            if matched_billing(run.preflight.after, sample, billed):
                return item, start
            baseline = run.preflight.after
            if (
                sample.key_usage_usd - baseline.key_usage_usd > billed
                or sample.account_usage_usd - baseline.account_usage_usd > billed
                or sample.key_byok_usage_usd != baseline.key_byok_usage_usd
                or sample.account_credits_usd != baseline.account_credits_usd
                or sample.key_limit_usd != baseline.key_limit_usd
            ):
                raise CollectionBlocked("unattributed_usage_or_billing_change")
        raise CollectionBlocked("account_counters_not_reconciled")
    except CollectionBlocked as exc:
        item = item.model_copy(
            update={
                "failure": str(exc),
                "failure_detail": exc.evidence if isinstance(exc, ProviderHTTPFailure) else None,
            }
        )
        _save(db, item)
        return item, start


def collect(
    plan: Plan,
    cases: dict[str, Case],
    root: Path,
    client: Transport,
    evidence: Preflight,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
    progress: Callable[[str], None] | None = None,
) -> None:
    scope(plan)
    verify_preflight(plan, evidence)
    if evidence.source != client.source:
        raise PackError("The preflight source differs from the collection transport.")
    if client.source == "openrouter_model_episode":
        age = (datetime.now(UTC) - evidence.checked_at).total_seconds()
        if not 0 <= age <= 120:
            raise CollectionBlocked("live_preflight_has_expired")
    before = client.billing()
    if before != evidence.after:
        raise CollectionBlocked("billing_changed_between_preflight_and_launch")
    evidence_sha = digest(encode(evidence))
    run = Launch(
        source=client.source,
        preflight=evidence,
        preflight_sha256=evidence_sha,
        run_id=sha256_json([plan.sha256, evidence_sha, "phase-a-initial"]),
    )
    with _db(root, fresh=True) as db:
        _meta(db, run, "launch")
        physical = 0
        billed = Decimal(0)
        seen: set[str] = set()
        epoch = clock()
        previous_start = None
        for row in plan.ordered[:24]:
            current = Driver.start(cases[row.task_id], run.run_id, row.assignment_id)
            while not current.frame.terminal:
                if physical >= MAX_REQUESTS or not _fits(plan, before, billed):
                    _meta(db, Ending(reason="budget_guard", assignment_id=row.assignment_id), "end")
                    return
                try:
                    body = current.request(plan)
                except InputLimit:
                    _meta(db, Ending(reason="input_limit", assignment_id=row.assignment_id), "end")
                    return
                physical += 1
                item, previous_start = _turn(
                    db,
                    plan,
                    client,
                    run,
                    current,
                    request_record(plan, run, row, current, physical, body),
                    body,
                    billed,
                    seen,
                    clock,
                    pause,
                    epoch,
                    previous_start,
                )
                if item.settlement:
                    billed += item.settlement.generation.meter.cost_usd
                if item.failure:
                    active = (
                        row.assignment_id
                        if not current.frame.terminal
                        else (
                            plan.ordered[row.order_index].assignment_id
                            if row.order_index < 24
                            else None
                        )
                    )
                    _meta(db, Ending(reason=item.failure, assignment_id=active), "end")
                    return
            if progress is not None:
                progress(
                    f"{row.order_index}/24 terminal · {physical} dispatches · USD {billed} settled"
                )
        _meta(db, Ending(reason="complete", assignment_id=None), "end")


def _replay_turn(
    plan: Plan,
    current: Driver,
    request: Turn,
    evidence: Turn,
    previous_start: int | None,
    seen: set[str],
) -> None:
    stage_fields = (
        "dispatched",
        "dispatch_start_ms",
        "response",
        "response_latency_ms",
        "settlement_lookups",
        "settlement",
        "step_sha256",
        "policy_version",
        "result_code",
        "billing_samples",
        "failure",
        "failure_detail",
    )
    defaults = {key: getattr(request, key) for key in stage_fields}
    if evidence.model_copy(update=defaults) != request:
        raise PackError("Retained reservation differs from the independently rendered request.")
    start = evidence.dispatch_start_ms
    if (
        evidence.dispatched != (start is not None)
        or (start is not None and start < 0)
        or (
            start is not None
            and previous_start is not None
            and start - previous_start < plan.settings.minimum_start_interval_seconds * 1000 - 1
        )
        or (evidence.response is not None and not evidence.dispatched)
        or (evidence.response is None) != (evidence.response_latency_ms is None)
        or (evidence.response_latency_ms is not None and evidence.response_latency_ms < 0)
        or (evidence.settlement_lookups and evidence.response is None)
        or len(evidence.settlement_lookups) > 9
        or any(event.outcome != "pending" for event in evidence.settlement_lookups[:-1])
        or any(
            (event.outcome == "receipt") != (event.receipt is not None)
            for event in evidence.settlement_lookups
        )
        or (evidence.failure_detail is not None and evidence.failure is None)
    ):
        raise PackError("The retained request has inconsistent dispatch or lookup evidence.")
    if evidence.settlement is not None:
        if (
            evidence.response is None
            or evidence.settlement.cancelled
            or not evidence.settlement_lookups
            or evidence.settlement_lookups[-1].receipt != evidence.settlement.generation
        ):
            raise PackError("The settled action has no corresponding response and lookup.")
        _settlement(plan, evidence.response, evidence.settlement.generation, seen)
        if _with_receipt(current, evidence, evidence.settlement) != evidence:
            raise PackError("Recorded action application differs from replay.")
    elif (
        evidence.billing_samples
        or evidence.step_sha256 is not None
        or evidence.policy_version is not None
        or evidence.result_code is not None
    ):
        raise PackError("An unverified settlement cannot advance the simulator.")


def verify_run(plan: Plan, cases: dict[str, Case], root: Path) -> Report:
    scope(plan)
    raw_sha = digest(_read(root / JOURNAL))
    with _db(root, readonly=True) as db:
        meta = dict(db.execute("SELECT kind,body FROM metadata"))
        if not {"launch"} <= meta.keys() <= {"launch", "end"}:
            raise PackError("Invalid initial Phase A journal metadata.")
        run = Launch.model_validate_json(meta["launch"])
        ending = Ending.model_validate_json(meta["end"]) if "end" in meta else None
        rows = db.execute("SELECT physical,body FROM turn ORDER BY physical").fetchall()
    if digest(_read(root / JOURNAL)) != raw_sha:
        raise PackError("Journal bytes changed during read-only verification.")
    if (
        encode(run) != meta["launch"]
        or (ending is not None and encode(ending) != meta["end"])
        or run.source != run.preflight.source
        or run.preflight_sha256 != digest(encode(run.preflight))
        or run.run_id != sha256_json([plan.sha256, run.preflight_sha256, "phase-a-initial"])
        or len(rows) > MAX_REQUESTS
    ):
        raise PackError("Initial Phase A journal failed the binding check.")
    verify_preflight(plan, run.preflight)
    before = run.preflight.after
    drivers: dict[str, Driver] = {}
    grouped: dict[str, list[Entry]] = {}
    seen: set[str] = set()
    settled = held = reconciled = Decimal(0)
    position = dispatches = logical = 0
    previous_start = None
    closed = False
    last: Turn | None = None
    for seq, (physical, raw) in enumerate(rows, 1):
        if closed or position >= 24 or physical != seq or not _fits(plan, before, settled):
            raise PackError("Dispatch followed a stop, unverified request or insufficient budget.")
        item = Turn.model_validate_json(raw)
        if encode(item) != raw:
            raise PackError("A request record is not canonical.")
        row = plan.ordered[position]
        current = drivers.get(row.assignment_id)
        if current is None:
            current = drivers[row.assignment_id] = Driver.start(
                cases[row.task_id], run.run_id, row.assignment_id
            )
        expected = request_record(plan, run, row, current, seq, current.request(plan))
        _replay_turn(plan, current, expected, item, previous_start, seen)
        grouped.setdefault(row.assignment_id, []).append(item)
        dispatches += item.dispatched
        previous_start = item.dispatch_start_ms
        if item.settlement:
            meter = item.settlement.generation.meter
            seen.add(meter.generation)
            settled += meter.cost_usd
            logical += 1
            if item.billing_samples and matched_billing(before, item.billing_samples[-1], settled):
                reconciled = settled
            else:
                closed = True
        else:
            held = item.reserve_usd
            closed = True
        closed |= item.failure is not None
        if current.frame.terminal:
            position += 1
        last = item
    active = plan.ordered[position].assignment_id if position < 24 else None
    stop = ending or Ending(reason="interrupted", assignment_id=active)
    if stop.assignment_id != active or (
        ending is not None
        and not (
            (stop.reason == "complete" and active is None and not closed)
            or (
                stop.reason == "budget_guard"
                and active is not None
                and not closed
                and not _fits(plan, before, settled)
            )
            or (stop.reason == "input_limit" and active is not None and not closed)
            or (last is not None and last.failure == stop.reason and closed)
        )
    ):
        raise PackError("Initial Phase A disposition disagrees with its replayed evidence.")
    trace = _summarize(
        plan,
        drivers,
        grouped,
        End(
            reason="budget_guard" if stop.reason == "budget_guard" else "interrupted",
            assignment_id=active,
        ),
    )[:24]
    return Report(
        source=run.source,
        plan_sha256=plan.sha256,
        journal_sha256=raw_sha,
        preflight_sha256=run.preflight_sha256,
        ending=stop,
        physical_reservations=len(rows),
        dispatch_markers=dispatches,
        logical_actions=logical,
        settled_usd=settled,
        held_usd=held,
        last_account_reconciled_usd=reconciled,
        account_reconciled=not held and not closed,
        trace=trace,
    )
