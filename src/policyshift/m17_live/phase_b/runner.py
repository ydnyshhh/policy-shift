"""Collect the approved frozen M17 extension without modifying Phase A."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import Literal

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest, PackError, _read
from policyshift.m17.journal import JOURNAL, End, Money, Trace, _db, _meta, _summarize
from policyshift.m17.phase_a.evidence import JOURNAL_SHA, SUMMARY_SHA, Evidence, verified
from policyshift.m17.phase_b.qualification import OUTPUT
from policyshift.m17.phase_b.scope import CAP, PHASE_A_ACTIONS, PHASE_A_SETTLED, Proposal, select
from policyshift.m17.plan import Plan, encode
from policyshift.m17_live.collection import (
    Clock,
    Ending,
    Launch,
    Pause,
    ReplayState,
    Turn,
    _read_segment,
    _replay_turn,
    _turn,
    _worker,
    request_record,
)
from policyshift.m17_live.dedicated import _receipt_path, _scope, _SplitClient
from policyshift.m17_live.preflight import (
    CONTROLS_SHA,
    HISTORICAL,
    Billing,
    LiveClient,
    Preflight,
    Source,
    controls_digest,
    expected_route,
    matched_billing,
)
from policyshift.m17_live.request56 import _verify_wire, normalized_billing
from policyshift.m17_live.request234 import _ReceiptWait
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.research.followup_live import historical_controls
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study.wire import InputLimit
from policyshift.study_live.settlement import Generation, generation_from

TARGET = Path("artifacts/m17/phase-b-live-v1")
APPROVED_PROPOSAL = "40ccf1a130b586ecc10584bc212f5027d05ae0c2a1ccc811aece9a11014ea8b4"
FIRST = PHASE_A_ACTIONS + 1
REMAINING = CAP - PHASE_A_SETTLED


@dataclass(frozen=True)
class Study:
    plan: Plan
    cases: dict[str, Case]
    proposal_sha256: Digest
    scope_sha256: Digest
    first_body_sha256: Digest
    final_phase_a_receipt: Generation
    phase_a_key_usage: Decimal
    phase_a_generations: frozenset[str]


class Offer(Preflight):
    schema_version: Literal["m17.2-live-preflight-1"] = "m17.2-live-preflight-1"
    review_status: Literal["review_pending"] = "review_pending"
    phase_a_journal_sha256: Digest = JOURNAL_SHA
    phase_a_summary_sha256: Digest = SUMMARY_SHA
    launcher_sha256: Digest
    first_body_sha256: Digest
    final_phase_a_receipt: Generation
    raw_billing: tuple[Billing, Billing]


class Report(Contract):
    schema_version: Literal["m17.2-live-replay-1"] = "m17.2-live-replay-1"
    review_status: Literal["review_pending"] = "review_pending"
    source: Source
    journal_sha256: Digest
    preflight_sha256: Digest
    plan_sha256: Digest
    approval_proposal_sha256: Digest
    phase_a_summary_sha256: Digest = SUMMARY_SHA
    phase_a_settled_usd: Money = PHASE_A_SETTLED
    cumulative_cap_usd: Money = CAP
    first_physical_request: int = FIRST
    last_physical_reservation: int | None
    ending: Ending
    dispatch_markers: int
    logical_actions: int
    phase_b_settled_usd: Money
    cumulative_settled_usd: Money
    held_usd: Money
    phase_b_last_account_reconciled_usd: Money
    account_reconciled: bool
    trace: tuple[Trace, ...]


def _launcher_sha() -> Digest:
    files = sorted(Path(__file__).resolve().parent.glob("*.py"))
    return sha256_json([[file.name, digest(_read(file))] for file in files])


def _bind_study(parent: Evidence, proposal: Proposal, proposal_sha: str) -> Study:
    phase = select(parent.plan, parent.cases).execution
    scope = sha256_json([row.model_dump(mode="json") for row in phase.ordered])
    last = parent.physical[PHASE_A_ACTIONS].turn
    if (
        proposal.plan_sha256 != parent.plan.sha256
        or proposal.phase_a_journal_sha256 != parent.report.journal_sha256
        or proposal.scoped_fixture_plan_sha256 != phase.sha256
        or proposal.scope_sha256 != scope
        or proposal.assignments != phase.ordered
        or proposal.first_study_physical_request != FIRST
        or proposal.funding.verified_phase_a_spend_usd != parent.report.settled_usd
        or proposal.funding.proposed_cumulative_inference_cap_usd != CAP
        or last.settlement is None
        or last.settlement.cancelled
        or not last.billing_samples
    ):
        raise PackError(
            "The approved proposal differs from the verified Phase A and Phase B scope."
        )
    prior_ids = set()
    for row in parent.report.trace:
        for entry in row.entries:
            if entry.settlement is None:
                raise PackError("Phase A contains an unsettled canonical entry.")
            prior_ids.add(entry.settlement.generation.meter.generation)
    if len(prior_ids) != PHASE_A_ACTIONS:
        raise PackError("The Phase A generation identities do not match the verified prefix.")
    return Study(
        phase,
        parent.cases,
        proposal_sha,
        scope,
        proposal.first_request_sha256,
        last.settlement.generation,
        last.billing_samples[-1].key_usage_usd,
        frozenset(prior_ids),
    )


def load() -> Study:
    raw = _read(OUTPUT / "launch-proposal.json")
    if digest(raw) != APPROVED_PROPOSAL:
        raise PackError("The local proposal differs from the approved M17.2 bytes.")
    return _bind_study(verified(), Proposal.model_validate_json(raw), APPROVED_PROPOSAL)


def _bind_launch(study: Study, offer: Offer) -> Launch:
    if (
        offer.plan_sha256 != study.plan.sha256
        or offer.scope_sha256 != study.scope_sha256
        or offer.approval_packet_sha256 != study.proposal_sha256
        or offer.launcher_sha256 != _launcher_sha()
        or offer.first_body_sha256 != study.first_body_sha256
        or offer.final_phase_a_receipt != study.final_phase_a_receipt
        or offer.phase_a_journal_sha256 != JOURNAL_SHA
        or offer.phase_a_summary_sha256 != SUMMARY_SHA
        or offer.route != expected_route(study.plan)
        or offer.route_sha256 != digest(encode(offer.route))
        or len({row.meter.generation for row in offer.controls}) != 3
        or (
            offer.source == "openrouter_model_episode"
            and (
                offer.approval_packet_sha256 != APPROVED_PROPOSAL
                or controls_digest(offer.controls) != CONTROLS_SHA
            )
        )
        or offer.maximum_inference_usd != CAP
        or offer.reserve_per_request_usd != study.plan.historical_request_reserve_usd
        or offer.before != offer.after
        or any(normalized_billing(row) != offer.after for row in offer.raw_billing)
        or offer.after.key_usage_usd != study.phase_a_key_usage
        or offer.after.key_byok_usage_usd != 0
    ):
        raise CollectionBlocked("phase_b_route_receipt_or_dedicated_key_evidence_unverified")
    if (
        min(offer.after.credit_remaining, *(r.key_remaining_usd for r in offer.raw_billing))
        < REMAINING
    ):
        raise CollectionBlocked("phase_b_key_or_prepaid_headroom_below_approved_cap")
    sha = digest(encode(offer))
    run = Launch(
        source=offer.source,
        preflight=offer,
        preflight_sha256=sha,
        run_id=sha256_json([study.proposal_sha256, sha, "phase-b-568"]),
    )
    row = study.plan.ordered[0]
    current = _worker(ReplayState(), study.cases, run, row)
    if digest(current.request(study.plan)) != study.first_body_sha256:
        raise PackError("The first live request differs from the qualified bytes.")
    return run


def preflight(
    study: Study,
    inference: LiveClient,
    history: LiveClient,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
) -> tuple[Offer, _ReceiptWait]:
    if inference.source != history.source:
        raise CollectionBlocked("mismatched_preflight_sources")
    route = inference.route(study.plan)
    new_scope, old_scope = _scope(inference), _scope(history)
    if new_scope[:2] != old_scope[:2] or new_scope[2] == old_scope[2]:
        raise CollectionBlocked("the_same_workspace_and_a_distinct_dedicated_key_are_required")
    originals = historical_controls(HISTORICAL)
    paths = frozenset(_receipt_path(row.meter.generation) for row in originals)
    split = _SplitClient(inference, history, paths)
    transport = _ReceiptWait(split, lambda _: None, clock, pause)
    before = split.billing()
    for original in (*originals, study.final_phase_a_receipt):
        raw = split._request(_receipt_path(original.meter.generation))
        details = raw.get("data")
        if (
            generation_from(raw) != original
            or not isinstance(details, dict)
            or details.get("cancelled") is not False
        ):
            raise CollectionBlocked("phase_b_historical_receipt_disagrees")
    after = split.billing()
    offer = Offer(
        source=transport.source,
        plan_sha256=study.plan.sha256,
        scope_sha256=study.scope_sha256,
        approval_packet_sha256=study.proposal_sha256,
        checked_at=datetime.now(UTC),
        route=route,
        route_sha256=digest(encode(route)),
        controls=originals,
        before=normalized_billing(before),
        after=normalized_billing(after),
        maximum_inference_usd=CAP,
        reserve_per_request_usd=study.plan.historical_request_reserve_usd,
        launcher_sha256=_launcher_sha(),
        first_body_sha256=study.first_body_sha256,
        final_phase_a_receipt=study.final_phase_a_receipt,
        raw_billing=(before, after),
    )
    _bind_launch(study, offer)
    return offer, transport


def _room(offer: Preflight, spent: Decimal) -> bool:
    return PHASE_A_SETTLED + spent + offer.reserve_per_request_usd <= CAP


def collect(
    study: Study,
    root: Path,
    offer: Offer,
    transport: _ReceiptWait,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
    progress: Callable[[str], None] | None = None,
) -> None:
    if root.exists():
        raise FileExistsError("A fresh Phase B collection directory is required.")
    run = _bind_launch(study, offer)
    if offer.source != transport.source:
        raise CollectionBlocked("phase_b_collection_source_mismatch")
    if not 0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120:
        raise CollectionBlocked("phase_b_preflight_expired")
    if transport.billing() != offer.after:
        raise CollectionBlocked("phase_b_billing_changed_before_dispatch")
    plan = study.plan
    state = ReplayState(seen=set(study.phase_a_generations))
    spent, physical, previous_start = Decimal(0), FIRST - 1, None
    with _db(root, fresh=True) as db:
        db.execute("CREATE TABLE billing_wire (seq INTEGER PRIMARY KEY, body BLOB NOT NULL)")
        _meta(db, offer, "preflight")
        _meta(db, run, "launch")

        def record(sample: Billing) -> None:
            with db:
                db.execute("INSERT INTO billing_wire(body) VALUES (?)", (encode(sample),))

        transport.record = record
        epoch = clock()
        for index, row in enumerate(plan.ordered):
            current = _worker(state, study.cases, run, row)
            while not current.frame.terminal:
                if not _room(offer, spent):
                    _meta(db, Ending(reason="budget_guard", assignment_id=row.assignment_id), "end")
                    return
                try:
                    body = current.request(plan)
                except InputLimit:
                    _meta(db, Ending(reason="input_limit", assignment_id=row.assignment_id), "end")
                    return
                physical += 1
                item = request_record(plan, run, row, current, physical, body)
                if physical == FIRST and item.request_sha256 != study.first_body_sha256:
                    raise PackError("First Phase B dispatch differs from the approved bytes.")
                item, previous_start = _turn(
                    db,
                    plan,
                    transport,
                    run,
                    current,
                    item,
                    body,
                    spent,
                    state.seen,
                    clock,
                    pause,
                    epoch,
                    previous_start,
                )
                if item.settlement is not None:
                    spent += item.settlement.generation.meter.cost_usd
                if item.failure is not None:
                    next_index = index + current.frame.terminal
                    active = (
                        plan.ordered[next_index].assignment_id
                        if next_index < len(plan.ordered)
                        else None
                    )
                    _meta(db, Ending(reason=item.failure, assignment_id=active), "end")
                    return
            if progress is not None:
                progress(
                    f"Phase B {index + 1}/{len(plan.ordered)} terminal | "
                    f"request {physical} | USD {spent} settled for Phase B"
                )
        _meta(db, Ending(reason="complete", assignment_id=None), "end")


def _scan(
    study: Study, run: Launch, rows: list[tuple[int, bytes]]
) -> tuple[ReplayState, list[Turn]]:
    plan = study.plan
    state = ReplayState(physical=FIRST - 1, seen=set(study.phase_a_generations))
    previous_start = None
    retained: list[Turn] = []
    for physical, raw in rows:
        if (
            state.closed
            or state.position >= len(plan.ordered)
            or physical != state.physical + 1
            or not _room(run.preflight, state.settled)
        ):
            raise PackError(
                "A Phase B reservation followed a stop or exceeded its scope or budget."
            )
        row = plan.ordered[state.position]
        worker = _worker(state, study.cases, run, row)
        body = worker.request(plan)
        expected = request_record(plan, run, row, worker, physical, body)
        item = Turn.model_validate_json(raw)
        if encode(item) != raw or (
            physical == FIRST and expected.request_sha256 != study.first_body_sha256
        ):
            raise PackError("Noncanonical Phase B turn or first request mismatch.")
        _replay_turn(plan, worker, expected, item, previous_start, state.seen)
        if any(
            event.elapsed_ms < 0
            or event.elapsed_ms >= 900000
            or (index and event.elapsed_ms < item.settlement_lookups[index - 1].elapsed_ms)
            for index, event in enumerate(item.settlement_lookups)
        ):
            raise PackError("A Phase B receipt lookup was outside its frozen retry window.")
        retained.append(item)
        state.grouped.setdefault(row.assignment_id, []).append(item)
        state.physical, state.last = physical, item
        state.dispatches += item.dispatched
        previous_start = item.dispatch_start_ms
        if item.settlement is None:
            state.held, state.closed = item.reserve_usd, True
        else:
            meter = item.settlement.generation.meter
            state.seen.add(meter.generation)
            state.settled += meter.cost_usd
            state.logical += 1
            if item.billing_samples and matched_billing(
                run.preflight.after, item.billing_samples[-1], state.settled
            ):
                state.reconciled = state.settled
            else:
                state.closed = True
        state.closed |= item.failure is not None
        state.position += worker.frame.terminal
    return state, retained


def verify(study: Study, root: Path) -> Report:
    sha, meta, rows = _read_segment(root)
    if not {"launch", "preflight"} <= meta.keys() <= {"launch", "preflight", "end"}:
        raise PackError("A Phase B journal lacks its launch evidence.")
    offer = Offer.model_validate_json(meta["preflight"])
    run = _bind_launch(study, offer)
    end = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    with _db(root, readonly=True) as db:
        billing_rows = db.execute("SELECT seq, body FROM billing_wire ORDER BY seq").fetchall()
    wire = [Billing.model_validate_json(raw) for _, raw in billing_rows]
    if (
        digest(_read(root / JOURNAL)) != sha
        or encode(offer) != meta["preflight"]
        or encode(run) != meta["launch"]
        or (end is not None and encode(end) != meta["end"])
        or billing_rows != [(i, encode(row)) for i, row in enumerate(wire, 1)]
    ):
        raise PackError("Phase B launch or raw billing records differ from independent replay.")
    state, turns = _scan(study, run, rows)
    _verify_wire(wire, turns, end)
    active = (
        study.plan.ordered[state.position] if state.position < len(study.plan.ordered) else None
    )
    active_id = active.assignment_id if active else None
    if end is not None:
        input_limit = False
        if active is not None and end.reason == "input_limit" and not state.closed:
            try:
                _worker(state, study.cases, run, active).request(study.plan)
            except InputLimit:
                input_limit = True
        if end.assignment_id != active_id or not (
            (end.reason == "complete" and active is None and not state.closed)
            or (
                end.reason == "budget_guard"
                and not _room(offer, state.settled)
                and not state.closed
            )
            or (state.closed and state.last is not None and end.reason == state.last.failure)
            or input_limit
        ):
            raise PackError("The stated Phase B stop disagrees with the replayed evidence.")
    else:
        end = Ending(reason="interrupted", assignment_id=active_id)
    if end.reason == "budget_guard":
        stop = End(reason="budget_guard", assignment_id=active_id)
    elif state.held and state.last is not None and state.last.dispatched:
        stop = End(reason="settlement_unavailable", assignment_id=active_id)
    else:
        stop = End(reason="interrupted", assignment_id=active_id)
    return Report(
        source=run.source,
        journal_sha256=sha,
        preflight_sha256=run.preflight_sha256,
        plan_sha256=run.preflight.plan_sha256,
        approval_proposal_sha256=study.proposal_sha256,
        last_physical_reservation=state.physical if turns else None,
        ending=end,
        dispatch_markers=state.dispatches,
        logical_actions=state.logical,
        phase_b_settled_usd=state.settled,
        cumulative_settled_usd=PHASE_A_SETTLED + state.settled,
        held_usd=state.held,
        phase_b_last_account_reconciled_usd=state.reconciled,
        account_reconciled=not state.held and state.reconciled == state.settled,
        trace=_summarize(study.plan, state.drivers, state.grouped, stop),
    )
