"""Bind the one-time replacement and carry both unresolved reservations."""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest, PackError, _read
from policyshift.m17.journal import Money
from policyshift.m17.phase_b.scope import CAP
from policyshift.m17.plan import encode
from policyshift.m17_live.collection import Turn, _read_segment, _worker, request_record
from policyshift.m17_live.phase_b.deferred import runner as deferred
from policyshift.m17_live.preflight import RouteEvidence, expected_route
from policyshift.procedural.spec import digest

TARGET = Path("artifacts/m17/phase-b-from-request-1013-deferred-v1")
DRAFT = Path("artifacts/m17/phase-b-request-1013-continuation-draft-v1.json")
MANIFEST = Path("artifacts/m17/phase-b-request-1013-launch-v1.json")
APPROVED = "005fdeed6f9b412aa1f2797d1707f05cf146dc2597a4f6cb318c71202f8ba2d7"


class Draft(Contract):
    schema_version: Literal["m17.2-request-1013-continuation-draft-1"] = (
        "m17.2-request-1013-continuation-draft-1"
    )
    approval_status: Literal["approval_pending"] = "approval_pending"
    review_status: Literal["review_pending"] = "review_pending"
    launcher_status: Literal["pending_linked_qualification"] = "pending_linked_qualification"
    paid_calls: Literal[0] = 0
    note: str
    parent_journal_sha256: Digest
    parent_summary_sha256: Digest
    previous_physical: int
    first_request: Turn
    verified_phase_b_actions: int
    scored_assignments: int
    model_and_route: RouteEvidence
    cumulative_settled_usd: Money
    carried_hold_usd: Money
    remaining_cap_after_hold_usd: Money


@dataclass(frozen=True)
class Restart:
    prefix: deferred.Prefix
    approved_sha256: Digest
    draft: Draft


class Manifest(Contract):
    schema_version: Literal["m17.2-deferred-restart-binding-1"] = "m17.2-deferred-restart-binding-1"
    review_status: Literal["review_pending"] = "review_pending"
    approved_sha256: Digest
    launcher_sha256: Digest
    offer_sha256: Digest
    parent_journal_sha256: Digest
    parent_summary_sha256: Digest
    verified_phase_b_actions: int
    first_physical: int
    first_logical: int
    carried_hold_usd: Money


class Report(Contract):
    schema_version: Literal["m17.2-deferred-restart-replay-1"] = "m17.2-deferred-restart-replay-1"
    review_status: Literal["review_pending"] = "review_pending"
    manifest: Manifest
    phase_b_applied_responses: int
    phase_b_independently_receipted_actions: int
    result: deferred.Report


def bind(original: deferred.Prefix, parent: Path, draft_raw: bytes) -> Restart:
    draft = Draft.model_validate_json(draft_raw)
    approved = digest(draft_raw)
    report = deferred.verify(original, parent)
    summary = _read(parent / "summary.json")
    sha, _, rows = _read_segment(parent)
    if not rows:
        raise PackError("The approved replacement has no stopped parent turn.")
    physical, payload = rows[-1]
    attempt = deferred.DeferredTurn.model_validate_json(payload)
    carried = original.report.result
    state, study = original.original.state, original.original.study
    if (
        (report.source == "openrouter_model_episode" and approved != APPROVED)
        or encode(report) != summary
        or sha != report.journal_sha256
        or sha != draft.parent_journal_sha256
        or digest(summary) != draft.parent_summary_sha256
        or report.ending.reason != "provider_timeout"
        or attempt.failure != "provider_timeout"
        or not attempt.dispatched
        or attempt.response is not None
        or attempt.settlement is not None
        or attempt.provisional_step_sha256 is not None
        or physical != attempt.physical
        or physical != draft.previous_physical
        or physical != state.physical
        or state.position >= len(study.plan.ordered)
        or report.suffix_dispatches != report.suffix_receipts + 1
        or report.suffix_responses_applied != report.suffix_receipts
        or report.unverified_assignments
        or draft.verified_phase_b_actions
        != carried.phase_b_logical_actions + report.suffix_receipts
        or draft.scored_assignments != sum(row.score is not None for row in report.trace)
        or draft.model_and_route != expected_route(study.plan)
        or draft.cumulative_settled_usd != report.cumulative_settled_usd
        or report.original_hold_usd != carried.held_usd
        or report.held_usd != report.original_hold_usd + attempt.reserve_usd
        or draft.carried_hold_usd != report.held_usd
        or draft.remaining_cap_after_hold_usd
        != CAP - report.cumulative_settled_usd - report.held_usd
    ):
        raise PackError(
            "The original timeout, preserved actions or holds differ from the approved draft."
        )
    row = study.plan.ordered[state.position]
    worker = _worker(state, study.cases, original.original.run, row)
    first = request_record(
        study.plan,
        original.original.run,
        row,
        worker,
        physical + 1,
        worker.request(study.plan),
    )
    if first != draft.first_request or (
        first.logical,
        first.request_sha256,
        first.request_bytes,
    ) != (attempt.logical, attempt.request_sha256, attempt.request_bytes):
        raise PackError("The first replacement does not reproduce the timed-out request.")

    state.logical, state.held, state.last = draft.verified_phase_b_actions, report.held_usd, attempt
    state.closed = False
    parent_funding = carried.model_copy(
        update={
            "journal_sha256": sha,
            "parent_summary_sha256": draft.parent_summary_sha256,
            "ending": report.ending,
            "phase_b_dispatches": carried.phase_b_dispatches + report.suffix_dispatches,
            "phase_b_logical_actions": draft.verified_phase_b_actions,
            "last_physical_reservation": physical,
            "cumulative_settled_usd": report.cumulative_settled_usd,
            "held_usd": report.held_usd,
            "trace": report.trace,
        }
    )
    prefix = replace(
        original,
        report=original.report.model_copy(update={"result": parent_funding}),
        root=parent,
        summary_sha256=draft.parent_summary_sha256,
        first=first,
    )
    return Restart(prefix, approved, draft)


def load() -> Restart:
    raw = _read(DRAFT)
    if digest(raw) != APPROVED:
        raise PackError("The local continuation draft differs from the owner-approved request.")
    return bind(deferred.load(), deferred.TARGET, raw)


def manifest(restart: Restart, offer: deferred.Offer) -> Manifest:
    deferred._verify_offer(restart.prefix, offer)
    files = sorted(Path(__file__).resolve().parent.glob("*.py"))
    launcher = sha256_json([[file.name, digest(_read(file))] for file in files])
    return Manifest(
        approved_sha256=restart.approved_sha256,
        launcher_sha256=launcher,
        offer_sha256=digest(encode(offer)),
        parent_journal_sha256=restart.draft.parent_journal_sha256,
        parent_summary_sha256=restart.draft.parent_summary_sha256,
        verified_phase_b_actions=restart.draft.verified_phase_b_actions,
        first_physical=restart.prefix.first.physical,
        first_logical=restart.prefix.first.logical,
        carried_hold_usd=restart.draft.carried_hold_usd,
    )


def verify(restart: Restart, root: Path, binding: Manifest) -> Report:
    _, meta, _ = _read_segment(root)
    offer = deferred.Offer.model_validate_json(meta["offer"])
    if binding != manifest(restart, offer):
        raise PackError("The journal differs from the frozen replacement binding.")
    result = deferred.verify(restart.prefix, root)
    return Report(
        manifest=binding,
        phase_b_applied_responses=binding.verified_phase_b_actions
        + result.suffix_responses_applied,
        phase_b_independently_receipted_actions=binding.verified_phase_b_actions
        + result.suffix_receipts,
        result=result,
    )
