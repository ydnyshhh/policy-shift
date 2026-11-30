"""Preserve the settled Phase B prefix while collecting an approved suffix."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from sqlite3 import Connection
from time import monotonic, sleep
from typing import Literal

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest, PackError, _read
from policyshift.m17.journal import (
    JOURNAL,
    End,
    Money,
    Receipt,
    Trace,
    _db,
    _meta,
    _save,
    _summarize,
    _with_receipt,
)
from policyshift.m17.phase_b.scope import CAP, PHASE_A_SETTLED
from policyshift.m17.plan import encode
from policyshift.m17_live.collection import (
    Clock,
    Ending,
    Launch,
    Pause,
    ReplayState,
    Turn,
    _read_segment,
    _replay_turn,
    _settlement,
    _worker,
    request_record,
)
from policyshift.m17_live.dedicated import _receipt_path, _scope, _SplitClient
from policyshift.m17_live.phase_b import runner as initial
from policyshift.m17_live.preflight import (
    Billing,
    LiveClient,
    RouteEvidence,
    Source,
    expected_route,
)
from policyshift.m17_live.request56 import normalized_billing
from policyshift.m17_live.request234 import RECEIPT_WINDOW, _ReceiptWait
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import ProviderHTTPFailure
from policyshift.study.wire import InputLimit
from policyshift.study_live.settlement import Generation, completion_from, generation_from

TARGET = Path("artifacts/m17/phase-b-from-request-585")
CURSOR = Path("artifacts/m17/phase-b-request-585-cursor-v1.json")
BILLING = Path("artifacts/m17/phase-b-request-584-billing-v1.json")
APPROVED_CURSOR = "c22c772947c6c8ab4bdc0032ce0ef2e7a1a7e7c1c090e41f3474ca05e0e7e958"
PREFIX_STOP = "unattributed_usage_or_billing_change"
SAMPLE_DELAYS = (0, 1, 2, 4, 8, 15, 30, 30)


class Cursor(Contract):
    schema_version: Literal["m17.2-continuation-cursor-1"] = "m17.2-continuation-cursor-1"
    approval_status: Literal["approval_pending"] = "approval_pending"
    review_status: Literal["review_pending"] = "review_pending"
    launcher_status: Literal["pending_linked_qualification"] = "pending_linked_qualification"
    paid_calls: Literal[0] = 0
    conditions: tuple[str, ...]
    prior_journal_sha256: Digest
    prior_summary_sha256: Digest
    post_stop_billing_sha256: Digest
    unchanged_plan_sha256: Digest
    unchanged_scope_sha256: Digest
    assignment_id: Digest
    applied_prefix: int
    next_physical: int
    next_logical: int
    first_new_request_bytes: int
    first_new_request_sha256: Digest
    outstanding_hold_usd: Money
    cumulative_cap_usd: Money
    cumulative_settled_usd: Money
    remaining_cumulative_usd: Money


@dataclass(frozen=True)
class Prefix:
    study: initial.Study
    root: Path
    report: initial.Report
    run: Launch
    state: ReplayState
    cursor: Cursor
    cursor_sha256: Digest


class Offer(Contract):
    schema_version: Literal["m17.2-linked-offer-1"] = "m17.2-linked-offer-1"
    review_status: Literal["review_pending"] = "review_pending"
    source: Source
    checked_at: datetime
    cursor_sha256: Digest
    launcher_sha256: Digest
    route: RouteEvidence
    last_receipt: Generation
    samples: tuple[Billing, Billing, Billing]


class Report(Contract):
    schema_version: Literal["m17.2-linked-replay-1"] = "m17.2-linked-replay-1"
    review_status: Literal["review_pending"] = "review_pending"
    source: Source
    parent_journal_sha256: Digest
    parent_summary_sha256: Digest
    journal_sha256: Digest
    offer_sha256: Digest
    approved_cursor_sha256: Digest
    ending: Ending
    applied_prefix: int
    suffix_dispatches: int
    phase_b_dispatches: int
    phase_b_logical_actions: int
    last_physical_reservation: int
    suffix_settled_usd: Money
    phase_b_settled_usd: Money
    cumulative_settled_usd: Money
    cumulative_cap_usd: Money = CAP
    held_usd: Money
    account_reconciled: bool
    preflight_outside_account_usd: Money
    suffix_outside_account_at_least_usd: Money
    trace: tuple[Trace, ...]


@dataclass
class Ledger:
    suffix: Decimal = Decimal(0)
    outside: Decimal = Decimal(0)


def _launcher() -> Digest:
    files = sorted(Path(__file__).resolve().parent.glob("*.py"))
    return sha256_json([[file.name, digest(_read(file))] for file in files])


def bind(study: initial.Study, parent: Path, cursor: Cursor, cursor_sha: Digest) -> Prefix:
    report = initial.verify(study, parent)
    sha, meta, rows = _read_segment(parent)
    raw_summary = _read(parent / "summary.json")
    run = initial._bind_launch(study, initial.Offer.model_validate_json(meta["preflight"]))
    state, _ = initial._scan(study, run, rows)
    last = state.last
    if (
        sha != cursor.prior_journal_sha256
        or digest(raw_summary) != cursor.prior_summary_sha256
        or encode(report) != raw_summary
        or report.ending.reason != PREFIX_STOP
        or state.position >= len(study.plan.ordered)
        or last is None
        or last.settlement is None
        or not state.closed
        or state.held != cursor.outstanding_hold_usd
        or state.held != 0
        or len(rows) != state.logical
        or state.logical != state.dispatches
        or state.logical != cursor.applied_prefix
        or cursor.next_physical != state.physical + 1
        or cursor.unchanged_plan_sha256 != study.plan.sha256
        or cursor.unchanged_scope_sha256 != study.scope_sha256
        or cursor.cumulative_cap_usd != CAP
        or cursor.cumulative_settled_usd != PHASE_A_SETTLED + state.settled
        or cursor.remaining_cumulative_usd != CAP - cursor.cumulative_settled_usd
        or (report.source == "openrouter_model_episode" and cursor_sha != APPROVED_CURSOR)
    ):
        raise PackError("The original stopped Phase B journal differs from the approved cursor.")
    active = study.plan.ordered[state.position]
    worker = _worker(state, study.cases, run, active)
    body = worker.request(study.plan)
    if (
        active.assignment_id != cursor.assignment_id
        or cursor.next_logical != len(worker.steps) + 1
        or (len(body), digest(body))
        != (cursor.first_new_request_bytes, cursor.first_new_request_sha256)
    ):
        raise PackError("The approved first resumed request differs from independent replay.")
    state.closed = False
    return Prefix(study, parent, report, run, state, cursor, cursor_sha)


def load() -> Prefix:
    raw = _read(CURSOR)
    if digest(raw) != APPROVED_CURSOR:
        raise PackError("The approved Phase B cursor differs from the retained file.")
    cursor = Cursor.model_validate_json(raw)
    if digest(_read(BILLING)) != cursor.post_stop_billing_sha256:
        raise PackError("The approved post-stop billing evidence changed.")
    return bind(initial.load(), initial.TARGET, cursor, APPROVED_CURSOR)


def _offer(prefix: Prefix, offer: Offer) -> Billing:
    before, middle, after = (normalized_billing(s) for s in offer.samples)
    original = prefix.run.preflight.after
    last = prefix.state.last
    if (
        offer.source != prefix.run.source
        or offer.cursor_sha256 != prefix.cursor_sha256
        or offer.launcher_sha256 != _launcher()
        or offer.route != expected_route(prefix.study.plan)
        or last is None
        or last.settlement is None
        or offer.last_receipt != last.settlement.generation
        or before != middle
        or middle != after
        or after.key_limit_usd != original.key_limit_usd
        or after.key_byok_usage_usd != original.key_byok_usage_usd
        or after.key_usage_usd - original.key_usage_usd != prefix.report.phase_b_settled_usd
        or after.account_usage_usd - original.account_usage_usd < prefix.report.phase_b_settled_usd
        or min(after.credit_remaining, *(s.key_remaining_usd for s in offer.samples))
        < prefix.cursor.remaining_cumulative_usd
    ):
        raise CollectionBlocked("linked_route_receipt_stable_billing_or_headroom_unverified")
    return after


def preflight(
    prefix: Prefix,
    inference: LiveClient,
    history: LiveClient,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
) -> tuple[Offer, _ReceiptWait]:
    route = inference.route(prefix.study.plan)
    first, second = _scope(inference), _scope(history)
    if inference.source != history.source or first[:2] != second[:2] or first[2] == second[2]:
        raise CollectionBlocked("distinct_dedicated_key_in_original_workspace_required")
    last = prefix.state.last
    assert last is not None and last.settlement is not None
    generation = last.settlement.generation
    raw = inference._request(_receipt_path(generation.meter.generation))
    detail = raw.get("data")
    if (
        generation_from(raw) != generation
        or not isinstance(detail, dict)
        or detail.get("cancelled") is not False
    ):
        raise CollectionBlocked("retained_request_584_receipt_not_confirmed")
    split = _SplitClient(inference, history, frozenset())
    first_sample = split.billing()
    pause(5)
    middle_sample = split.billing()
    pause(5)
    final_sample = split.billing()
    offer = Offer(
        source=split.source,
        checked_at=datetime.now(UTC),
        cursor_sha256=prefix.cursor_sha256,
        launcher_sha256=_launcher(),
        route=route,
        last_receipt=generation,
        samples=(first_sample, middle_sample, final_sample),
    )
    _offer(prefix, offer)
    return offer, _ReceiptWait(split, lambda _: None, clock, pause)


def _room(prefix: Prefix, before: Billing, ledger: Ledger) -> bool:
    exposure = ledger.suffix + prefix.study.plan.historical_request_reserve_usd
    return (
        exposure <= prefix.cursor.remaining_cumulative_usd
        and exposure <= before.key_remaining_usd
        and exposure + ledger.outside <= before.credit_remaining
    )


def _posted(before: Billing, raw: Billing, billed: Decimal) -> Decimal | None:
    after = normalized_billing(raw)
    if (
        after.key_limit_usd != before.key_limit_usd
        or after.key_byok_usage_usd != before.key_byok_usage_usd
        or after.account_credits_usd != before.account_credits_usd
    ):
        raise CollectionBlocked("linked_key_or_prepaid_terms_changed")
    account = after.account_usage_usd - before.account_usage_usd
    if after.key_usage_usd - before.key_usage_usd == billed and account >= billed:
        return account - billed
    return None


def _turn(
    db: Connection,
    prefix: Prefix,
    before: Billing,
    transport: _ReceiptWait,
    ledger: Ledger,
    item: Turn,
    body: bytes,
    *,
    previous: float | None,
    epoch: float,
    clock: Clock,
    pause: Pause,
) -> tuple[Turn, float]:
    plan = prefix.study.plan
    row = plan.ordered[prefix.state.position]
    worker = _worker(prefix.state, prefix.study.cases, prefix.run, row)
    _save(db, item, reserve=True)
    if previous is not None:
        pause(max(0, previous + plan.settings.minimum_start_interval_seconds - clock()))
    started = clock()
    item = item.model_copy(
        update={"dispatched": True, "dispatch_start_ms": int((started - epoch) * 1000)}
    )
    _save(db, item)
    try:
        response = completion_from(transport.complete(body))
        item = item.model_copy(
            update={"response": response, "response_latency_ms": int((clock() - started) * 1000)}
        )
        _save(db, item)
        if response.meter.generation in prefix.state.seen:
            raise CollectionBlocked("duplicate_generation_identity")
        lookups = transport.lookups(response.meter.generation)
        item = item.model_copy(update={"settlement_lookups": lookups})
        _save(db, item)
        receipt = lookups[-1].receipt if lookups else None
        if receipt is None:
            raise CollectionBlocked("generation_settlement_unavailable")
        _settlement(plan, response, receipt, prefix.state.seen)
        applied = _with_receipt(worker, item, Receipt(generation=receipt))
        assert isinstance(applied, Turn)
        item = applied
        _save(db, item)
        prefix.state.seen.add(receipt.meter.generation)
        ledger.suffix += receipt.meter.cost_usd
        for delay in SAMPLE_DELAYS:
            pause(delay)
            raw = transport.client.billing()
            item = item.model_copy(update={"billing_samples": (*item.billing_samples, raw)})
            _save(db, item)
            excess = _posted(before, raw, ledger.suffix)
            if excess is not None:
                ledger.outside = max(ledger.outside, excess)
                return item, started
        raise CollectionBlocked("linked_dedicated_settlement_not_reconciled")
    except CollectionBlocked as exc:
        item = item.model_copy(
            update={
                "failure": str(exc),
                "failure_detail": exc.evidence if isinstance(exc, ProviderHTTPFailure) else None,
            }
        )
        _save(db, item)
        return item, started


def collect(
    prefix: Prefix,
    root: Path,
    offer: Offer,
    transport: _ReceiptWait,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
    progress: Callable[[str], None] | None = None,
) -> None:
    if root.exists():
        raise FileExistsError("A fresh linked Phase B journal is required.")
    before = _offer(prefix, offer)
    if (
        transport.source != offer.source
        or not 0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120
        or normalized_billing(transport.client.billing()) != before
        or digest(_read(prefix.root / JOURNAL)) != prefix.report.journal_sha256
        or digest(_read(prefix.root / "summary.json")) != prefix.cursor.prior_summary_sha256
    ):
        raise CollectionBlocked("linked_launch_preflight_expired_or_changed")
    plan, state = prefix.study.plan, prefix.state
    physical, previous = state.physical, None
    ledger = Ledger()
    with _db(root, fresh=True) as db:
        _meta(db, offer, "offer")
        epoch = clock()
        while state.position < len(plan.ordered):
            row = plan.ordered[state.position]
            worker = _worker(state, prefix.study.cases, prefix.run, row)
            if not _room(prefix, before, ledger):
                _meta(db, Ending(reason="budget_guard", assignment_id=row.assignment_id), "end")
                return
            try:
                body = worker.request(plan)
            except InputLimit:
                _meta(db, Ending(reason="input_limit", assignment_id=row.assignment_id), "end")
                return
            physical += 1
            item = request_record(plan, prefix.run, row, worker, physical, body)
            if physical == prefix.cursor.next_physical and (
                item.request_sha256 != prefix.cursor.first_new_request_sha256
                or item.logical != prefix.cursor.next_logical
            ):
                raise PackError("The first linked dispatch differs from its approved bytes.")
            item, previous = _turn(
                db,
                prefix,
                before,
                transport,
                ledger,
                item,
                body,
                previous=previous,
                epoch=epoch,
                clock=clock,
                pause=pause,
            )
            state.position += worker.frame.terminal
            if item.failure is not None:
                active = (
                    plan.ordered[state.position].assignment_id
                    if state.position < len(plan.ordered)
                    else None
                )
                _meta(db, Ending(reason=item.failure, assignment_id=active), "end")
                return
            if worker.frame.terminal and progress is not None:
                progress(
                    f"Phase B {state.position}/{len(plan.ordered)} terminal | request {physical} | "
                    f"USD {prefix.cursor.cumulative_settled_usd + ledger.suffix} cumulative"
                )
        _meta(db, Ending(reason="complete", assignment_id=None), "end")


def _scan(
    prefix: Prefix,
    before: Billing,
    rows: list[tuple[int, bytes]],
) -> tuple[Ledger, bool, int]:
    state, plan = prefix.state, prefix.study.plan
    ledger = Ledger()
    previous, suffix_dispatches, reconciled = None, 0, True
    for physical, raw in rows:
        if (
            state.closed
            or physical != state.physical + 1
            or state.position >= len(plan.ordered)
            or not _room(prefix, before, ledger)
        ):
            raise PackError("The linked reservation follows a stop or exceeds scope or funding.")
        row = plan.ordered[state.position]
        worker = _worker(state, prefix.study.cases, prefix.run, row)
        expected = request_record(plan, prefix.run, row, worker, physical, worker.request(plan))
        item = Turn.model_validate_json(raw)
        if encode(item) != raw or (
            physical == prefix.cursor.next_physical
            and (
                item.request_sha256 != prefix.cursor.first_new_request_sha256
                or item.logical != prefix.cursor.next_logical
            )
        ):
            raise PackError("The linked request no longer matches the approved cursor.")
        _replay_turn(plan, worker, expected, item, previous, state.seen)
        if len(item.billing_samples) > len(SAMPLE_DELAYS) or any(
            not 0 <= event.elapsed_ms < RECEIPT_WINDOW * 1000
            or (index and event.elapsed_ms < item.settlement_lookups[index - 1].elapsed_ms)
            for index, event in enumerate(item.settlement_lookups)
        ):
            raise PackError("A linked turn exceeds the approved polling policy.")
        previous = item.dispatch_start_ms
        state.last, state.physical = item, physical
        state.grouped.setdefault(row.assignment_id, []).append(item)
        state.dispatches += item.dispatched
        suffix_dispatches += item.dispatched
        if item.settlement is None:
            state.held, state.closed, reconciled = item.reserve_usd, True, False
        else:
            meter = item.settlement.generation.meter
            state.seen.add(meter.generation)
            ledger.suffix += meter.cost_usd
            state.logical += 1
            reconciled = False
            for index, sample in enumerate(item.billing_samples, 1):
                final = index == len(item.billing_samples)
                try:
                    excess = _posted(before, sample, ledger.suffix)
                except CollectionBlocked as exc:
                    if not final or (item.failure is not None and item.failure != str(exc)):
                        raise PackError(
                            "The linked raw billing error disagrees with the turn."
                        ) from exc
                    break
                if excess is not None:
                    if not final or item.failure is not None:
                        raise PackError("The linked turn continued polling after settlement.")
                    ledger.outside = max(ledger.outside, excess)
                    reconciled = True
            state.closed = not reconciled
        state.closed |= item.failure is not None
        state.position += worker.frame.terminal
    return ledger, reconciled, suffix_dispatches


def verify(prefix: Prefix, root: Path) -> Report:
    journal, meta, rows = _read_segment(root)
    if not {"offer"} <= meta.keys() <= {"offer", "end"}:
        raise PackError("The linked journal lacks its launch evidence.")
    offer = Offer.model_validate_json(meta["offer"])
    end = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    if encode(offer) != meta["offer"] or (end is not None and encode(end) != meta["end"]):
        raise PackError("The linked journal metadata is noncanonical.")
    before = _offer(prefix, offer)
    state, plan = prefix.state, prefix.study.plan
    ledger, reconciled, suffix_dispatches = _scan(prefix, before, rows)
    row = plan.ordered[state.position] if state.position < len(plan.ordered) else None
    active = row.assignment_id if row else None
    if end is not None:
        input_limited = False
        if row is not None and end.reason == "input_limit" and not state.closed:
            try:
                _worker(state, prefix.study.cases, prefix.run, row).request(plan)
            except InputLimit:
                input_limited = True
        if end.assignment_id != active or not (
            (end.reason == "complete" and active is None and not state.closed)
            or (
                end.reason == "budget_guard"
                and not _room(prefix, before, ledger)
                and not state.closed
            )
            or (state.closed and state.last is not None and state.last.failure == end.reason)
            or input_limited
        ):
            raise PackError("The linked disposition differs from its independent replay.")
    else:
        end = Ending(reason="interrupted", assignment_id=active)
    if end.reason == "budget_guard":
        stop = End(reason="budget_guard", assignment_id=active)
    elif state.held and state.last is not None and state.last.dispatched:
        stop = End(reason="settlement_unavailable", assignment_id=active)
    else:
        stop = End(reason="interrupted", assignment_id=active)
    return Report(
        source=offer.source,
        ending=end,
        parent_journal_sha256=prefix.report.journal_sha256,
        parent_summary_sha256=prefix.cursor.prior_summary_sha256,
        journal_sha256=journal,
        approved_cursor_sha256=prefix.cursor_sha256,
        offer_sha256=digest(encode(offer)),
        applied_prefix=prefix.cursor.applied_prefix,
        suffix_dispatches=suffix_dispatches,
        phase_b_dispatches=state.dispatches,
        phase_b_logical_actions=state.logical,
        last_physical_reservation=state.physical,
        suffix_settled_usd=ledger.suffix,
        phase_b_settled_usd=prefix.report.phase_b_settled_usd + ledger.suffix,
        cumulative_settled_usd=prefix.cursor.cumulative_settled_usd + ledger.suffix,
        held_usd=state.held,
        account_reconciled=reconciled and not state.held,
        preflight_outside_account_usd=before.account_usage_usd
        - prefix.run.preflight.after.account_usage_usd
        - prefix.report.phase_b_settled_usd,
        suffix_outside_account_at_least_usd=ledger.outside,
        trace=_summarize(plan, state.drivers, state.grouped, stop),
    )
