"""Keep generation sequential and move receipt verification off the dispatch path."""

from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from sqlite3 import Connection
from time import monotonic, sleep
from typing import Literal, Protocol

from pydantic import AwareDatetime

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
)
from policyshift.m17.phase_b.scope import CAP
from policyshift.m17.plan import encode
from policyshift.m17_live.collection import (
    Clock,
    Ending,
    Pause,
    Transport,
    Turn,
    _read_segment,
    _replay_turn,
    _settlement,
    _worker,
    request_record,
)
from policyshift.m17_live.dedicated import _scope, _SplitClient
from policyshift.m17_live.phase_b.linked import runner as linked
from policyshift.m17_live.phase_b.linked.replacement import runner as replacement
from policyshift.m17_live.preflight import (
    Billing,
    LiveClient,
    LookupEvent,
    RouteEvidence,
    expected_route,
)
from policyshift.m17_live.request56 import normalized_billing
from policyshift.m17_live.request234 import RECEIPT_WINDOW, _ReceiptWait
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import ProviderHTTPFailure, cost_ceiling
from policyshift.study.wire import InputLimit
from policyshift.study_live.settlement import Completion, completion_from

TARGET = Path("artifacts/m17/phase-b-from-request-712-deferred-v1")
PARENT_JOURNAL = "c586456aa276a7b00d57a66b3eddfec749b5eaf79c2344a53db5a8c6ba92e088"
PARENT_SUMMARY = "f3765eb230031d11159818c94a72f9a5afca05b769e6f6769027e8dac8b5382d"
FIRST = 712


@dataclass(frozen=True)
class Prefix:
    recovery: replacement.Replacement
    report: replacement.Report
    root: Path
    summary_sha256: Digest
    first: Turn

    @property
    def original(self) -> linked.Prefix:
        return self.recovery.prefix


class Offer(Contract):
    protocol: Literal["phase-b-deferred-settlement-v1"] = "phase-b-deferred-settlement-v1"
    launcher_sha256: Digest
    checked_at: AwareDatetime
    parent_journal_sha256: Digest
    parent_summary_sha256: Digest
    route: RouteEvidence
    billing: Billing
    first_request: Turn


class DeferredTurn(Turn):
    provisional_step_sha256: Digest | None = None
    receipt_booked_after: int | None = None
    receipt_error: str | None = None


class Report(Contract):
    protocol: Literal["phase-b-deferred-settlement-v1"] = "phase-b-deferred-settlement-v1"
    source: Literal["openrouter_model_episode", "synthetic_qa_fixture"]
    review_status: Literal["review_pending"] = "review_pending"
    parent_journal_sha256: Digest
    journal_sha256: Digest
    ending: Ending
    cumulative_cap_usd: Money = CAP
    cumulative_settled_usd: Money
    held_usd: Money
    original_hold_usd: Money
    suffix_dispatches: int
    suffix_responses_applied: int
    suffix_receipts: int
    unverified_assignments: tuple[Digest, ...]
    trace: tuple[Trace, ...]


class Lookup(Protocol):
    def lookups(self, generation_id: str) -> tuple[LookupEvent, ...]: ...


@dataclass(frozen=True)
class Work:
    item: DeferredTurn
    step_version: int
    step_code: str
    future: Future[tuple[LookupEvent, ...]]


@dataclass
class Ledger:
    settled: Decimal = Decimal(0)
    reserved: Decimal = Decimal(0)

    def fits(self, prefix: Prefix, offer: Offer) -> bool:
        additional = self.settled + self.reserved + prefix.first.reserve_usd
        base = prefix.report.result
        return (
            base.cumulative_settled_usd + base.held_usd + additional <= CAP
            and base.held_usd + additional
            <= min(offer.billing.credit_remaining, offer.billing.key_remaining_usd)
        )

    def book(self, item: DeferredTurn) -> None:
        assert item.settlement is not None
        self.settled += item.settlement.generation.meter.cost_usd
        self.reserved -= item.reserve_usd


def _launcher() -> Digest:
    return sha256_json(
        [
            [path.name, digest(_read(path))]
            for path in sorted(Path(__file__).resolve().parent.glob("*.py"))
        ]
    )


def bind(recovery: replacement.Replacement, parent: Path) -> Prefix:
    report = replacement.verify(recovery, parent)
    raw = _read(parent / "summary.json")
    original = recovery.prefix
    state, result = original.state, report.result
    last = state.last
    if (
        encode(report) != raw
        or result.ending.reason != "openrouter_http_400"
        or last is None
        or last.response is not None
        or last.settlement is not None
        or last.failure_detail != {"status": 400}
        or not last.dispatched
        or not state.closed
        or state.position >= len(original.study.plan.ordered)
        or state.held != result.held_usd
        or not state.held
        or (
            result.source == "openrouter_model_episode"
            and (
                result.journal_sha256 != PARENT_JOURNAL
                or digest(raw) != PARENT_SUMMARY
                or (state.physical + 1, state.logical) != (FIRST, 142)
            )
        )
    ):
        raise PackError("The held HTTP 400 attempt does not match the preserved Phase B prefix.")
    row = original.study.plan.ordered[state.position]
    worker = _worker(state, original.study.cases, original.run, row)
    first = request_record(
        original.study.plan,
        original.run,
        row,
        worker,
        state.physical + 1,
        worker.request(original.study.plan),
    )
    if (first.logical, first.request_sha256, first.request_bytes) != (
        last.logical,
        last.request_sha256,
        last.request_bytes,
    ):
        raise PackError("The first new request differs from the rejected logical action.")
    return Prefix(recovery, report, parent, digest(raw), first)


def load() -> Prefix:
    return bind(replacement.load(), replacement.TARGET)


def _verify_offer(prefix: Prefix, offer: Offer) -> None:
    if (
        offer.launcher_sha256 != _launcher()
        or offer.parent_journal_sha256 != prefix.report.result.journal_sha256
        or offer.parent_summary_sha256 != prefix.summary_sha256
        or offer.route != expected_route(prefix.original.study.plan)
        or offer.billing != normalized_billing(offer.billing)
        or offer.billing.key_byok_usage_usd != 0
        or offer.first_request != prefix.first
        or not Ledger().fits(prefix, offer)
    ):
        raise CollectionBlocked("deferred_continuation_binding_or_headroom_unverified")


def preflight(prefix: Prefix, inference: LiveClient, history: LiveClient) -> Offer:
    dedicated, shared = _scope(inference), _scope(history)
    if (
        inference.source != history.source
        or dedicated[:2] != shared[:2]
        or dedicated[2] == shared[2]
    ):
        raise CollectionBlocked("distinct_dedicated_key_in_original_workspace_required")
    split = _SplitClient(inference, history, frozenset())
    offer = Offer(
        launcher_sha256=_launcher(),
        checked_at=datetime.now(UTC),
        parent_journal_sha256=prefix.report.result.journal_sha256,
        parent_summary_sha256=prefix.summary_sha256,
        route=inference.route(prefix.original.study.plan),
        billing=normalized_billing(split.billing()),
        first_request=prefix.first,
    )
    _verify_offer(prefix, offer)
    return offer


def _valid_response(prefix: Prefix, reply: Completion, seen: set[str]) -> None:
    plan = prefix.original.study.plan
    meter = reply.meter
    if (
        reply.model not in (plan.route.model, plan.route.upstream_model)
        or reply.provider not in ("Wafer", plan.route.provider_slug)
        or meter.generation in seen
        or not 0 < meter.prompt <= plan.route.context_tokens
        or not 0 <= meter.completion <= plan.settings.max_completion_tokens
        or not 0
        <= meter.cost_usd
        <= min(prefix.first.reserve_usd, cost_ceiling(meter.prompt, meter.completion))
        or (reply.cached is not None and not 0 <= reply.cached <= meter.prompt)
        or (reply.reasoning is not None and not 0 <= reply.reasoning <= meter.completion)
    ):
        raise CollectionBlocked("deferred_response_identity_or_meter_unverified")


def _reap(
    prefix: Prefix,
    db: Connection,
    jobs: list[Work],
    ledger: Ledger,
    physical: int,
) -> bool:
    invalid = False
    for work in tuple(jobs):
        if not work.future.done():
            continue
        jobs.remove(work)
        item = work.item
        try:
            events = work.future.result()
        except CollectionBlocked as exc:
            _save(db, item.model_copy(update={"receipt_error": str(exc)}))
            continue
        item = item.model_copy(update={"settlement_lookups": events})
        receipt = events[-1].receipt if events else None
        if receipt is not None:
            assert item.response is not None
            try:
                _settlement(prefix.original.study.plan, item.response, receipt, set())
            except CollectionBlocked as exc:
                invalid = True
                item = item.model_copy(update={"receipt_error": str(exc)})
            else:
                item = item.model_copy(
                    update={
                        "settlement": Receipt(generation=receipt),
                        "receipt_booked_after": physical,
                        "step_sha256": item.provisional_step_sha256,
                        "policy_version": work.step_version,
                        "result_code": work.step_code,
                    }
                )
                ledger.book(item)
        _save(db, item)
    return invalid


def collect(
    prefix: Prefix,
    root: Path,
    offer: Offer,
    inference: Transport,
    lookup: Lookup,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
    progress: Callable[[str], None] | None = None,
) -> None:
    _verify_offer(prefix, offer)
    if (
        not 0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120
        or inference.source != prefix.report.result.source
        or digest(_read(prefix.root / JOURNAL)) != offer.parent_journal_sha256
        or digest(_read(prefix.root / "summary.json")) != offer.parent_summary_sha256
    ):
        raise CollectionBlocked("deferred_launch_preflight_expired_or_changed")
    original = prefix.original
    plan, state = original.study.plan, original.state
    physical, previous = state.physical, None
    ledger = Ledger()
    jobs: list[Work] = []
    stop: str | None = None
    with _db(root, fresh=True) as db:
        _meta(db, offer, "offer")
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="m17-receipt") as workers:
            epoch = clock()
            while state.position < len(plan.ordered):
                row = plan.ordered[state.position]
                if _reap(prefix, db, jobs, ledger, physical):
                    stop = "deferred_receipt_mismatch"
                    break
                if not ledger.fits(prefix, offer):
                    if jobs:
                        wait([job.future for job in jobs], return_when=FIRST_COMPLETED)
                        continue
                    stop = "budget_guard"
                    break
                worker = _worker(state, original.study.cases, original.run, row)
                try:
                    body = worker.request(plan)
                except InputLimit:
                    stop = "input_limit"
                    break
                physical += 1
                request = request_record(plan, original.run, row, worker, physical, body)
                if physical == prefix.first.physical and request != prefix.first:
                    raise PackError("The first dispatch differs from the frozen continuation.")
                item = DeferredTurn.model_validate(request.model_dump())
                _save(db, item, reserve=True)
                ledger.reserved += item.reserve_usd
                if previous is not None:
                    pause(max(0, previous + plan.settings.minimum_start_interval_seconds - clock()))
                previous = clock()
                item = item.model_copy(
                    update={
                        "dispatched": True,
                        "dispatch_start_ms": int((previous - epoch) * 1000),
                    }
                )
                _save(db, item)
                try:
                    reply = completion_from(inference.complete(body))
                    item = item.model_copy(
                        update={
                            "response": reply,
                            "response_latency_ms": int((clock() - previous) * 1000),
                        }
                    )
                    _save(db, item)
                    _valid_response(prefix, reply, state.seen)
                except CollectionBlocked as exc:
                    stop = str(exc)
                    _save(
                        db,
                        item.model_copy(
                            update={
                                "failure": stop,
                                "failure_detail": exc.evidence
                                if isinstance(exc, ProviderHTTPFailure)
                                else None,
                            }
                        ),
                    )
                    break
                state.seen.add(reply.meter.generation)
                step = worker.apply(reply)
                item = item.model_copy(update={"provisional_step_sha256": digest(encode(step))})
                _save(db, item)
                jobs.append(
                    Work(
                        item,
                        step.policy_version,
                        step.result.code,
                        workers.submit(lookup.lookups, reply.meter.generation),
                    )
                )
                if worker.frame.terminal:
                    state.position += 1
                    if progress is not None:
                        progress(
                            f"Phase B {state.position}/{len(plan.ordered)} terminal | "
                            f"request {physical} | receipts verifying in background"
                        )
            # Finish scheduled lookups and keep holds for any unverified costs.
            if jobs:
                wait([job.future for job in jobs])
                invalid = _reap(prefix, db, jobs, ledger, physical)
                if invalid and stop is None:
                    stop = "deferred_receipt_mismatch"
            active = (
                plan.ordered[state.position].assignment_id
                if state.position < len(plan.ordered)
                else None
            )
            _meta(db, Ending(reason=stop or "complete", assignment_id=active), "end")


def receipt_worker(key: str) -> Lookup:
    class Receipts:
        def lookups(self, generation_id: str) -> tuple[LookupEvent, ...]:
            client = LiveClient(key)
            return _ReceiptWait(client, lambda _: None, monotonic, sleep).lookups(generation_id)

    return Receipts()


def verify(prefix: Prefix, root: Path) -> Report:
    sha, meta, rows = _read_segment(root)
    if not {"offer"} <= meta.keys() <= {"offer", "end"}:
        raise PackError("Deferred journal lacks its protocol binding.")
    offer = Offer.model_validate_json(meta["offer"])
    end = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    if encode(offer) != meta["offer"] or (end is not None and encode(end) != meta["end"]):
        raise PackError("Deferred journal metadata is noncanonical.")
    _verify_offer(prefix, offer)
    original = prefix.original
    state, plan = original.state, original.study.plan
    books: dict[int, list[DeferredTurn]] = defaultdict(list)
    last_physical = rows[-1][0] if rows else state.physical
    ledger = Ledger()
    previous, last, dispatches, applied, receipted = None, None, 0, 0, 0
    unverified: set[Digest] = set()
    invalid_receipt = False
    for physical, data in rows:
        if (
            physical != state.physical + 1
            or state.position >= len(plan.ordered)
            or (last is not None and last.provisional_step_sha256 is None)
            or not ledger.fits(prefix, offer)
        ):
            raise PackError("A deferred dispatch follows a missing action or exceeds the cap.")
        item = DeferredTurn.model_validate_json(data)
        if encode(item) != data or item.physical != physical or item.billing_samples:
            raise PackError("A deferred turn does not match its durable physical identity.")
        row = plan.ordered[state.position]
        worker = _worker(state, original.study.cases, original.run, row)
        request = request_record(plan, original.run, row, worker, physical, worker.request(plan))
        if physical == prefix.first.physical and request != prefix.first:
            raise PackError("The first deferred dispatch differs from the checked prefix.")
        base = Turn.model_validate(item.model_dump(include=set(Turn.model_fields)))
        provisional = item.provisional_step_sha256 is not None
        if (
            (item.settlement is not None) != (item.receipt_booked_after is not None)
            or (
                item.settlement is not None
                and (
                    item.receipt_error is not None
                    or item.step_sha256 != item.provisional_step_sha256
                    or not provisional
                )
            )
            or (provisional and (item.response is None or item.failure is not None))
            or (not provisional and (item.settlement_lookups or item.receipt_error))
            or any(
                not 0 <= event.elapsed_ms < RECEIPT_WINDOW * 1000
                or (idx and event.elapsed_ms < item.settlement_lookups[idx - 1].elapsed_ms)
                for idx, event in enumerate(item.settlement_lookups)
            )
        ):
            raise PackError("A deferred turn has inconsistent reply or receipt evidence.")
        _replay_turn(plan, worker, request, base, previous, state.seen)
        ledger.reserved += item.reserve_usd
        if item.receipt_booked_after is not None:
            if not physical <= item.receipt_booked_after <= last_physical:
                raise PackError("The receipt was booked outside its observable request range.")
            books[item.receipt_booked_after].append(item)
            receipted += 1
        if item.response is not None and provisional:
            _valid_response(prefix, item.response, state.seen)
            state.seen.add(item.response.meter.generation)
            if item.settlement is None:
                step = worker.apply(item.response)
                if digest(encode(step)) != item.provisional_step_sha256:
                    raise PackError("The provisional action differs from deterministic replay.")
                unverified.add(row.assignment_id)
                latest = item.settlement_lookups[-1].receipt if item.settlement_lookups else None
                if latest is not None:
                    try:
                        _settlement(plan, item.response, latest, set())
                    except CollectionBlocked as exc:
                        if item.receipt_error != str(exc):
                            raise PackError("The rejected receipt differs from replay.") from exc
                        invalid_receipt = True
                    else:
                        raise PackError("A matching receipt was retained without booking.")
            applied += 1
        elif item.settlement is not None:
            raise PackError("A receipt has no provisional action.")
        for entry in books.pop(physical, []):
            ledger.book(entry)
        state.grouped.setdefault(row.assignment_id, []).append(item)
        state.physical, last, previous = physical, item, item.dispatch_start_ms
        state.position += worker.frame.terminal
        dispatches += item.dispatched

    active_row = plan.ordered[state.position] if state.position < len(plan.ordered) else None
    active = active_row.assignment_id if active_row else None
    if end is not None:
        input_limited = False
        if end.reason == "input_limit" and active_row is not None:
            try:
                _worker(state, original.study.cases, original.run, active_row).request(plan)
            except InputLimit:
                input_limited = True
        if end.assignment_id != active or not (
            (end.reason == "complete" and active is None and not invalid_receipt)
            or (end.reason == "budget_guard" and not ledger.fits(prefix, offer))
            or (end.reason == "deferred_receipt_mismatch" and invalid_receipt)
            or (
                last is not None
                and last.failure == end.reason
                and last.provisional_step_sha256 is None
            )
            or input_limited
        ):
            raise PackError("Deferred disposition differs from independent replay.")
    else:
        end = Ending(reason="interrupted", assignment_id=active)
    stop = End(
        reason="budget_guard" if end.reason == "budget_guard" else "interrupted",
        assignment_id=active,
    )
    trace = _summarize(plan, state.drivers, state.grouped, stop)
    trace = tuple(
        row.model_copy(update={"status": "infrastructure_interrupted", "score": None})
        if row.assignment.assignment_id in unverified
        else row
        for row in trace
    )
    return Report(
        source=prefix.report.result.source,
        parent_journal_sha256=offer.parent_journal_sha256,
        journal_sha256=sha,
        ending=end,
        cumulative_settled_usd=prefix.report.result.cumulative_settled_usd + ledger.settled,
        held_usd=prefix.report.result.held_usd + ledger.reserved,
        original_hold_usd=prefix.report.result.held_usd,
        suffix_dispatches=dispatches,
        suffix_responses_applied=applied,
        suffix_receipts=receipted,
        unverified_assignments=tuple(sorted(unverified)),
        trace=trace,
    )
