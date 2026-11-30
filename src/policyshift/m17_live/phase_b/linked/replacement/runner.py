"""Bind request 599 to the billed cancellation without applying an action for 598."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import Literal

from pydantic import AwareDatetime, ConfigDict

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest, PackError, _read
from policyshift.m17.journal import Money, Receipt
from policyshift.m17.phase_b.scope import CAP, PHASE_A_SETTLED
from policyshift.m17.plan import encode
from policyshift.m17_live.collection import Clock, Pause, Turn, _worker, request_record
from policyshift.m17_live.dedicated import _receipt_path, _scope, _SplitClient
from policyshift.m17_live.phase_b.linked import runner as linked
from policyshift.m17_live.preflight import LiveClient, RouteEvidence, expected_route
from policyshift.m17_live.request234 import _ReceiptWait
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study_live.settlement import Generation, generation_from

TARGET = Path("artifacts/m17/phase-b-from-request-599")
DRAFT = Path("artifacts/m17/phase-b-request-599-replacement-draft-v1.json")
CANCELLATION = Path("artifacts/m17/phase-b-request-598-cancellation-v1.json")
APPROVED = "78ec1b03703db5a8feb94112ec251b8afb6d49761a11437b117be5dc1206a9a1"


class Draft(Contract):
    model_config = ConfigDict(extra="ignore")
    schema_version: Literal["m17.2-request-599-replacement-draft-1"] = (
        "m17.2-request-599-replacement-draft-1"
    )
    review_status: Literal["review_pending"] = "review_pending"
    paid_calls: Literal[0] = 0
    approved_cumulative_cap_usd: Money
    cancellation_sha256: Digest
    cancelled_charge_usd: Money
    carried_hold_after_verified_cancellation_usd: Money
    first_request: Turn
    last_cancellation_physical: int
    original_phase_b_journal_sha256: Digest
    parent_journal_sha256: Digest
    parent_summary_sha256: Digest
    plan_sha256: Digest
    scope_sha256: Digest
    prefix_actions_preserved: int
    prefix_scored_assignments: int
    reconciled_cumulative_settled_usd: Money
    remaining_cumulative_usd: Money
    route: RouteEvidence


class Cancellation(Contract):
    model_config = ConfigDict(extra="ignore")
    schema_version: Literal["m17.2-request-598-cancellation-1"] = "m17.2-request-598-cancellation-1"
    review_status: Literal["review_pending"] = "review_pending"
    paid_calls: Literal[0] = 0
    cancellation: Literal[True] = True
    timeout_response_available: Literal[False] = False
    physical_request: int
    generation: Generation
    created_at: AwareDatetime
    provider_request_id: str
    original_journal_sha256: Digest
    original_summary_sha256: Digest
    logical_actions_applied: int
    billed_cancellation_usd: Money
    reconciled_phase_b_settled_usd: Money
    reconciled_cumulative_settled_usd: Money
    remaining_cumulative_usd: Money


@dataclass(frozen=True)
class Replacement:
    prefix: linked.Prefix
    approved_sha256: Digest
    cancellation_sha256: Digest
    cancellation: Cancellation


class Report(Contract):
    schema_version: Literal["m17.2-replacement-replay-1"] = "m17.2-replacement-replay-1"
    review_status: Literal["review_pending"] = "review_pending"
    approved_draft_sha256: Digest
    cancellation_sha256: Digest
    cancelled_physical: int
    cancelled_receipt: Receipt
    result: linked.Report


def _launcher_sha() -> Digest:
    files = sorted(Path(__file__).resolve().parent.glob("*.py"))
    return sha256_json([[file.name, digest(_read(file))] for file in files])


def bind(
    original: linked.Prefix,
    parent: Path,
    draft_raw: bytes,
    cancellation_raw: bytes,
) -> Replacement:
    draft = Draft.model_validate_json(draft_raw)
    proof = Cancellation.model_validate_json(cancellation_raw)
    approval_sha, proof_sha = digest(draft_raw), digest(cancellation_raw)
    report = linked.verify(original, parent)
    state = original.state
    attempt = state.last
    billed = proof.generation.meter.cost_usd
    cumulative = report.cumulative_settled_usd + billed
    phase_b_total = report.phase_b_settled_usd + billed
    if (report.source == "openrouter_model_episode" and approval_sha != APPROVED) or (
        proof_sha != draft.cancellation_sha256
        or _read(parent / "summary.json") != encode(report)
        or draft.parent_summary_sha256 != digest(encode(report))
        or draft.parent_summary_sha256 != proof.original_summary_sha256
        or draft.parent_journal_sha256 != report.journal_sha256
        or draft.parent_journal_sha256 != proof.original_journal_sha256
        or draft.original_phase_b_journal_sha256 != report.parent_journal_sha256
        or draft.scope_sha256 != original.study.scope_sha256
        or draft.plan_sha256 != original.study.plan.sha256
        or draft.route != expected_route(original.study.plan)
        or report.ending.reason != "provider_timeout"
        or not state.closed
        or attempt is None
        or attempt.response is not None
        or attempt.settlement is not None
        or attempt.failure != "provider_timeout"
        or not attempt.dispatched
        or attempt.physical != state.physical
        or attempt.physical != proof.physical_request
        or attempt.physical != draft.last_cancellation_physical
        or draft.first_request.physical != attempt.physical + 1
        or state.logical != draft.prefix_actions_preserved
        or state.logical != proof.logical_actions_applied
        or state.logical + 1 != state.dispatches
        or draft.prefix_scored_assignments != sum(row.score is not None for row in report.trace)
        or proof.generation.meter.generation in state.seen
        or proof.generation.model != draft.route.upstream
        or proof.generation.provider != "Wafer"
        or proof.generation.is_byok
        or not 0 < billed <= state.held
        or draft.cancelled_charge_usd != billed
        or proof.billed_cancellation_usd != billed
        or draft.carried_hold_after_verified_cancellation_usd != 0
        or draft.approved_cumulative_cap_usd != CAP
        or proof.reconciled_phase_b_settled_usd != phase_b_total
        or proof.reconciled_cumulative_settled_usd != cumulative
        or draft.reconciled_cumulative_settled_usd != cumulative
        or proof.remaining_cumulative_usd != CAP - cumulative
        or draft.remaining_cumulative_usd != CAP - cumulative
        or cumulative != PHASE_A_SETTLED + phase_b_total
    ):
        raise PackError("The cancelled attempt or funding differs from the approved replacement.")
    row = original.study.plan.ordered[state.position]
    worker = _worker(state, original.study.cases, original.run, row)
    body = worker.request(original.study.plan)
    first = request_record(original.study.plan, original.run, row, worker, state.physical + 1, body)
    if first != draft.first_request or (
        first.logical,
        first.request_sha256,
        first.request_bytes,
    ) != (attempt.logical, attempt.request_sha256, attempt.request_bytes):
        raise PackError("The replacement does not reproduce the cancelled request body.")

    settled_attempt = attempt.model_copy(
        update={"settlement": Receipt(generation=proof.generation, cancelled=True)}
    )
    entries = state.grouped[row.assignment_id]
    if entries[-1] != attempt:
        raise PackError("The cancelled attempt is out of sequence in the replay.")
    entries[-1] = state.last = settled_attempt
    state.seen.add(proof.generation.meter.generation)
    state.held, state.closed, state.settled = Decimal(0), False, phase_b_total
    receipt_prefix = original.report.model_copy(
        update={
            "journal_sha256": report.journal_sha256,
            "phase_b_settled_usd": phase_b_total,
        }
    )
    cursor = original.cursor.model_copy(
        update={
            "prior_journal_sha256": report.journal_sha256,
            "prior_summary_sha256": draft.parent_summary_sha256,
            "post_stop_billing_sha256": proof_sha,
            "assignment_id": first.assignment_id,
            "applied_prefix": state.logical,
            "next_physical": first.physical,
            "next_logical": first.logical,
            "first_new_request_bytes": first.request_bytes,
            "first_new_request_sha256": first.request_sha256,
            "outstanding_hold_usd": draft.carried_hold_after_verified_cancellation_usd,
            "cumulative_settled_usd": cumulative,
            "remaining_cumulative_usd": draft.remaining_cumulative_usd,
        }
    )
    binding = sha256_json([approval_sha, proof_sha, _launcher_sha()])
    prefix = replace(
        original,
        root=parent,
        report=receipt_prefix,
        cursor=cursor,
        cursor_sha256=binding,
    )
    return Replacement(prefix, approval_sha, proof_sha, proof)


def load() -> Replacement:
    raw = _read(DRAFT)
    if digest(raw) != APPROVED:
        raise PackError("The request 599 draft is not the exact approved proposal.")
    return bind(linked.load(), linked.TARGET, raw, _read(CANCELLATION))


def preflight(
    recovery: Replacement,
    inference: LiveClient,
    history: LiveClient,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
) -> tuple[linked.Offer, _ReceiptWait]:
    prefix, proof = recovery.prefix, recovery.cancellation
    route = inference.route(prefix.study.plan)
    dedicated, shared = _scope(inference), _scope(history)
    if (
        inference.source != history.source
        or dedicated[:2] != shared[:2]
        or dedicated[2] == shared[2]
    ):
        raise CollectionBlocked("distinct_dedicated_key_in_original_workspace_required")
    envelope = inference._request(_receipt_path(proof.generation.meter.generation))
    raw = envelope.get("data")
    if (
        generation_from(envelope) != proof.generation
        or not isinstance(raw, dict)
        or raw.get("cancelled") is not True
        or raw.get("request_id") != proof.provider_request_id
        or not isinstance(created := raw.get("created_at"), str)
        or datetime.fromisoformat(created) != proof.created_at
    ):
        raise CollectionBlocked("request_598_cancellation_receipt_changed")
    split = _SplitClient(inference, history, frozenset())
    before = split.billing()
    pause(5)
    during = split.billing()
    pause(5)
    after = split.billing()
    offer = linked.Offer(
        source=split.source,
        checked_at=datetime.now(UTC),
        cursor_sha256=prefix.cursor_sha256,
        launcher_sha256=linked._launcher(),
        route=route,
        last_receipt=proof.generation,
        samples=(before, during, after),
    )
    linked._offer(prefix, offer)
    return offer, _ReceiptWait(split, lambda _: None, clock, pause)


def verify(recovery: Replacement, root: Path) -> Report:
    return Report(
        approved_draft_sha256=recovery.approved_sha256,
        cancellation_sha256=recovery.cancellation_sha256,
        cancelled_physical=recovery.cancellation.physical_request,
        cancelled_receipt=Receipt(generation=recovery.cancellation.generation, cancelled=True),
        result=linked.verify(recovery.prefix, root),
    )
