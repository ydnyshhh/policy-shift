"""Recover request 233's retained response and continue with its original dedicated key."""

import argparse
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from re import fullmatch
from time import monotonic, sleep
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import JOURNAL, Money, Receipt, _db, _meta, _with_receipt
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import approval, dedicated, request56, request233
from policyshift.m17_live.collection import (
    Clock,
    Ending,
    Launch,
    Pause,
    ReplayState,
    Report,
    Turn,
    _drive,
    _read_segment,
    _report,
    _scan,
    _settlement,
    _worker,
)
from policyshift.m17_live.continuation import ROOT
from policyshift.m17_live.preflight import (
    CAP,
    HISTORICAL,
    Billing,
    LiveClient,
    LookupEvent,
    Preflight,
    RouteEvidence,
    Source,
    expected_route,
    preflight,
    verify_preflight,
)
from policyshift.m17_live.request51 import Link
from policyshift.m17_live.request56 import PrecisionClient, normalized_billing
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.research.followup_live import historical_controls
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import ProviderHTTPFailure
from policyshift.study_live.settlement import Generation, generation_from

STOP = 233
TARGET = ROOT / "phase-a-from-request-234"
PACKET = ROOT / "phase-a-request-234-proposal-v3"
PROOF = ROOT / "phase-a-request-234-recovery-receipt.json"
PARENT_JOURNAL = "18e18699838c376e730129cd495cf25c267f18a55a284e193e35b0dd166c8425"
PARENT_SUMMARY = "2954725ade614c4cdb43fbdfe3f0566a8401d1b0ba848f591cfd71516f186801"
PARENT_PROPOSAL = "ee99704787e4815af7be095d377159f947e8068db6e49f0fb40776db65fdb1e5"
STOP_REASON = "generation_settlement_unavailable"
RECEIPT_DELAYS = (0, 1, 2, 4, 8, 25, 75, 180, 420)
RECEIPT_WINDOW = 900


class ReceiptProof(Contract):
    schema_version: Literal["m17-request233-recovery-receipt-1"]
    review_status: Literal["review_pending"]
    paid_calls_after_stop: Literal[0]
    physical_request: Literal[233]
    journal_sha256: Digest
    summary_sha256: Digest
    checked_at: datetime
    status: int
    receipt: Generation | None
    cancelled: bool | None


class Proposal(Contract):
    schema_version: Literal["m17-request-234-dedicated-3"] = "m17-request-234-dedicated-3"
    review_status: Literal["review_pending"] = "review_pending"
    source: Source
    launcher_sha256: Digest
    plan_sha256: Digest
    parent_journal_sha256: Digest
    parent_summary_sha256: Digest
    parent_proposal_sha256: Digest = PARENT_PROPOSAL
    receipt_proof_sha256: Digest
    parent_preflight_sha256: Digest
    prior_billing: Billing
    run_id: Digest
    route: RouteEvidence
    late_receipt: Receipt
    late_step_sha256: Digest
    next_physical: int
    next_logical: int
    assignment_id: Digest
    request_sha256: Digest
    request_bytes: int
    through_assignment: Literal[24] = 24
    cumulative_cap_usd: Money = CAP
    recovered_actions: int
    settled_usd: Money
    remaining_usd: Money
    reserve_usd: Money


@dataclass
class Recovery:
    proposal: Proposal
    state: ReplayState


class _ReceiptWait(PrecisionClient):
    """Allow a bounded late settlement using GET while the original reserve stays held."""

    def __init__(
        self, client: LiveClient, record: Callable[[Billing], None], clock: Clock, pause: Pause
    ) -> None:
        super().__init__(client, record)
        self.clock = clock
        self.pause = pause

    def lookups(self, generation_id: str) -> tuple[LookupEvent, ...]:
        if not fullmatch(r"gen-[A-Za-z0-9_-]{1,120}", generation_id):
            raise CollectionBlocked("invalid_generation_identity")
        started = self.clock()
        events: list[LookupEvent] = []
        retry_after = 0
        for delay in RECEIPT_DELAYS:
            delay = max(delay, retry_after)
            if self.clock() - started + delay >= RECEIPT_WINDOW:
                break
            self.pause(delay)
            elapsed_seconds = self.clock() - started
            if elapsed_seconds >= RECEIPT_WINDOW:
                break
            elapsed_ms = int(elapsed_seconds * 1000)
            try:
                raw = self._request(dedicated._receipt_path(generation_id))
                data = raw.get("data")
                if not isinstance(data, dict) or data.get("cancelled") is not False:
                    raise CollectionBlocked("uncancelled_generation_record_unverified")
                events.append(
                    LookupEvent(
                        outcome="receipt", receipt=generation_from(raw), elapsed_ms=elapsed_ms
                    )
                )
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
                        elapsed_ms=elapsed_ms,
                    )
                )
                if not retry:
                    break
                delay_hint = detail.get("retry_after_seconds") if detail else None
                retry_date = detail.get("retry_after_utc") if detail else None
                if isinstance(retry_date, str):
                    seconds = (
                        datetime.fromisoformat(retry_date) - datetime.now(UTC)
                    ).total_seconds()
                    delay_hint = max(0, int(seconds) + 1)
                retry_after = delay_hint if isinstance(delay_hint, int) else 0
        return tuple(events)


def _restore(plan: Plan, state: ReplayState, receipt: Receipt) -> Turn:
    last = state.last
    if (
        not state.closed
        or (state.physical, state.dispatches) != (STOP, STOP)
        or (state.logical, len(state.seen)) != (STOP - 1, STOP - 1)
        or state.held != plan.historical_request_reserve_usd
        or last is None
        or last.physical != STOP
        or last.failure != STOP_REASON
        or not last.dispatched
        or last.response is None
        or last.settlement is not None
        or receipt.cancelled
        or state.settled + receipt.generation.meter.cost_usd >= CAP
    ):
        raise PackError("Recovery requires exactly one unapplied request 233 and its late receipt.")
    worker = state.drivers[last.assignment_id]
    entries = state.grouped[last.assignment_id]
    if worker.frame.terminal or last.logical != len(worker.steps) + 1 or entries[-1] != last:
        raise PackError("Request 233 is outside the replayed logical sequence.")
    _settlement(plan, last.response, receipt.generation, state.seen)
    applied = _with_receipt(worker, last, receipt)
    assert isinstance(applied, Turn) and applied.step_sha256 is not None
    entries[-1] = applied
    state.position += int(worker.frame.terminal)
    state.seen.add(receipt.generation.meter.generation)
    state.logical += 1
    state.settled += receipt.generation.meter.cost_usd
    state.reconciled = state.settled
    state.held = Decimal(0)
    state.closed = False
    state.last = None
    return applied


def prepare(plan: Plan, cases: dict[str, Case]) -> Recovery:
    prefix = request233.prepare(plan, cases)
    packet = _read(request233.PACKET / "proposal.json")
    report = request233.verify_segment(plan, cases, prefix)
    summary = _read(request233.TARGET / "summary.json")
    journal_sha, meta, _ = _read_segment(request233.TARGET)
    if (
        packet != encode(prefix.proposal)
        or digest(packet) != PARENT_PROPOSAL
        or journal_sha != PARENT_JOURNAL
        or report.journal_sha256 != journal_sha
        or digest(summary) != PARENT_SUMMARY
        or summary != encode(report)
        or report.ending.reason != STOP_REASON
    ):
        raise PackError("The original request 233 stop differs from its independent replay.")
    raw = _read(PROOF)
    proof = ReceiptProof.model_validate_json(raw)
    if (proof.journal_sha256, proof.summary_sha256) != (journal_sha, PARENT_SUMMARY):
        raise PackError("The receipt proof does not refer to the preserved request 233.")
    if proof.status != 200 or proof.receipt is None or proof.cancelled is not False:
        raise CollectionBlocked(
            f"Request 233 has no uncancelled provider receipt (HTTP {proof.status})."
        )
    receipt = Receipt(generation=proof.receipt)
    parent = Launch.model_validate_json(meta["launch"])
    state = prefix.state
    applied = _restore(plan, state, receipt)
    assert applied.step_sha256 is not None
    row = plan.ordered[state.position]
    worker = _worker(state, cases, parent, row)
    body = worker.request(plan)
    return Recovery(
        Proposal(
            source=report.source,
            launcher_sha256=digest(_read(Path(__file__))),
            plan_sha256=plan.sha256,
            parent_journal_sha256=journal_sha,
            parent_summary_sha256=PARENT_SUMMARY,
            receipt_proof_sha256=digest(raw),
            parent_preflight_sha256=parent.preflight_sha256,
            prior_billing=parent.preflight.after,
            run_id=parent.run_id,
            route=expected_route(plan),
            late_receipt=receipt,
            late_step_sha256=applied.step_sha256,
            next_physical=state.physical + 1,
            next_logical=len(worker.steps) + 1,
            assignment_id=row.assignment_id,
            request_sha256=digest(body),
            request_bytes=len(body),
            recovered_actions=state.logical,
            settled_usd=state.settled,
            remaining_usd=CAP - state.settled,
            reserve_usd=plan.historical_request_reserve_usd,
        ),
        state,
    )


def _posted_on_dedicated_key(before: Billing, after: Billing, cost: Decimal) -> bool:
    return (
        before.key_limit_usd == after.key_limit_usd
        and before.key_byok_usage_usd == after.key_byok_usage_usd
        and before.account_credits_usd == after.account_credits_usd
        and after.key_usage_usd - before.key_usage_usd == cost
        and before.key_remaining_usd - after.key_remaining_usd == cost
        and after.account_usage_usd - before.account_usage_usd >= cost
    )


def _bind(
    plan: Plan, proposal: Proposal, offer: Preflight, wire: list[Billing]
) -> tuple[Launch, Link]:
    verify_preflight(plan, offer, prior=proposal.settled_usd)
    cost = proposal.late_receipt.generation.meter.cost_usd
    if (
        offer.source != proposal.source
        or offer.route != proposal.route
        or len(wire) != 3
        or [normalized_billing(row) for row in wire] != [offer.after] * 3
        or any(row.key_remaining_usd < proposal.remaining_usd for row in wire)
        or not _posted_on_dedicated_key(proposal.prior_billing, offer.after, cost)
    ):
        raise CollectionBlocked("The dedicated key does not match request 233's settled charge.")
    return Launch(
        source=offer.source,
        preflight=offer,
        preflight_sha256=digest(encode(offer)),
        run_id=proposal.run_id,
    ), Link(
        proposal_sha256=digest(encode(proposal)),
        parent_journal_sha256=proposal.parent_journal_sha256,
        next_request_sha256=proposal.request_sha256,
        fresh_receipt=proposal.late_receipt,
    )


def _require_approval(sha: str) -> None:
    if approval.APPROVED_REQUEST234_SHA256 != sha:
        raise CollectionBlocked("The exact request 234 continuation proposal is unbound.")


def _collect(
    plan: Plan,
    cases: dict[str, Case],
    recovered: Recovery,
    inference: LiveClient,
    history: LiveClient,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
) -> None:
    proposal = recovered.proposal
    if proposal.source == "openrouter_model_episode":
        _require_approval(digest(encode(proposal)))
    new_scope, old_scope = dedicated._scope(inference), dedicated._scope(history)
    if new_scope[:2] != old_scope[:2] or new_scope[2] == old_scope[2]:
        raise CollectionBlocked("The dedicated key must be distinct and in the original workspace.")
    historical = frozenset(
        dedicated._receipt_path(row.meter.generation) for row in historical_controls(HISTORICAL)
    )
    wire: list[Billing] = []
    transport = _ReceiptWait(
        dedicated._SplitClient(inference, history, historical), wire.append, clock, pause
    )
    offer = preflight(plan, transport, prior=proposal.settled_usd)
    raw = inference._request(
        dedicated._receipt_path(proposal.late_receipt.generation.meter.generation)
    )
    data = raw.get("data")
    if (
        not isinstance(data, dict)
        or data.get("cancelled") is not False
        or generation_from(raw) != proposal.late_receipt.generation
    ):
        raise CollectionBlocked("The fresh receipt differs from request 233's recovery proof.")
    transport.billing()
    run, link = _bind(plan, proposal, offer, wire)
    if not 0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120:
        raise CollectionBlocked("The request 234 preflight expired.")
    with _db(TARGET, fresh=True) as db:
        with db:
            db.execute("CREATE TABLE billing_wire (seq INTEGER PRIMARY KEY, body BLOB NOT NULL)")
            db.executemany(
                "INSERT INTO billing_wire(body) VALUES (?)", [(encode(row),) for row in wire]
            )
        _meta(db, run, "launch")
        _meta(db, link, "link")

        def record(sample: Billing) -> None:
            with db:
                db.execute("INSERT INTO billing_wire(body) VALUES (?)", (encode(sample),))

        transport.record = record
        end = _drive(
            db,
            plan,
            cases,
            transport,
            run,
            recovered.state,
            clock,
            pause,
            lambda message: print(message, flush=True),
            first_request_sha256=link.next_request_sha256,
        )
        _meta(db, end, "end")


def verify_segment(plan: Plan, cases: dict[str, Case], recovered: Recovery) -> Report:
    sha, meta, rows = _read_segment(TARGET)
    if not {"launch", "link"} <= meta.keys() <= {"launch", "link", "end"}:
        raise PackError("The request 234 journal has no verified link.")
    run = Launch.model_validate_json(meta["launch"])
    link = Link.model_validate_json(meta["link"])
    end = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    with _db(TARGET, readonly=True) as db:
        raw = db.execute("SELECT seq, body FROM billing_wire ORDER BY seq").fetchall()
    wire = [Billing.model_validate_json(body) for _, body in raw]
    if (
        digest(_read(TARGET / JOURNAL)) != sha
        or raw != [(i, encode(row)) for i, row in enumerate(wire, 1)]
        or encode(run) != meta["launch"]
        or encode(link) != meta["link"]
        or (end is not None and encode(end) != meta["end"])
        or (run, link) != _bind(plan, recovered.proposal, run.preflight, wire[:3])
    ):
        raise PackError("The request 234 journal differs from the verified link.")
    request56._verify_wire(wire[3:], [Turn.model_validate_json(body) for _, body in rows], end)
    _scan(plan, cases, run, rows, recovered.state, first_request_sha256=link.next_request_sha256)
    return _report(plan, run, sha, recovered.state, end, prior=recovered.proposal.settled_usd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "check", "resume", "verify"))
    args = parser.parse_args()
    try:
        if args.mode == "resume" and TARGET.exists():
            raise PackError("The request 234 journal already exists.")
        plan, cases = load_inputs(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m12-v2/qa-final"),
            Path("configs/experiments/m17-wafer-historical.json"),
        )
        verify_plan(plan, ROOT / "plan")
        recovered = prepare(plan, cases)
        raw = encode(recovered.proposal)
        sha = digest(raw)
        files = {"proposal.json": raw, "SHA256SUMS": f"{sha}  proposal.json\n".encode()}
        if args.mode == "prepare" and not PACKET.exists():
            _write_tree(PACKET, files)
        _inventory(PACKET, set(files))
        if any(_read(PACKET / name) != content for name, content in files.items()):
            raise PackError("The request 234 proposal differs from independent replay.")
        if args.mode in ("prepare", "check"):
            print(f"Offline request 234 · {recovered.state.logical} actions · proposal {sha}")
            return 0
        if args.mode == "resume":
            _require_approval(sha)
            _collect(
                plan,
                cases,
                recovered,
                LiveClient(os.environ.get(request233.KEY_ENV, "")),
                LiveClient(os.environ.get("OPENROUTER_API_KEY", "")),
            )
            recovered = prepare(plan, cases)
        report = verify_segment(plan, cases, recovered)
        path = TARGET / "summary.json"
        if args.mode == "resume":
            with path.open("xb") as out:
                out.write(encode(report))
        elif path.is_file() and _read(path) != encode(report):
            raise PackError("The request 234 summary differs from independent replay.")
        terminal = sum(row.terminal is not None for row in report.trace)
        print(f"Request 234 segment · {report.ending.reason} · {terminal}/24 terminal")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 234 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
