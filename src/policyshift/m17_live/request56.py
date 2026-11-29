"""Qualify the linked M17.1 request 56 launcher and retain raw billing evidence."""

import argparse
import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import Literal
from urllib.parse import urlencode

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import JOURNAL, Money, Receipt, _db, _meta
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import approval, request51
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
    _worker,
)
from policyshift.m17_live.continuation import ROOT
from policyshift.m17_live.preflight import (
    CAP,
    Billing,
    LiveClient,
    Preflight,
    RouteEvidence,
    Source,
    expected_route,
    matched_billing,
    preflight,
    verify_preflight,
)
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study_live.settlement import Generation, generation_from

TARGET = ROOT / "phase-a-from-request-56"
PACKET = ROOT / "phase-a-request-56-proposal"
STOP = 55
PARENT_JOURNAL = "807d80d581a9fa89cae8e044cd8fa3f1f96513127fff1a8d7ffe58105eb4bc37"
PARENT_SUMMARY = "216839677909b9ba1ad7c6e41456c6a6a2998744d2bf3232ac766afb79c57bb8"
PARENT_PACKET = "64f4f97679dc9a8db22dfa290e5443b45fe35903662f5bc994804b35f74597f9"
AUDIT_SHA = "c98035e039548d73f5929f4df42074beaa23e975007a5a3e5577b16311618cff"
STOP_REASON = "account_counters_not_reconciled"
BALANCE_ERROR = "remaining_key_balance_disagrees_with_limit_and_usage"
# Bounded to the redundant remaining-key field and far below billed USD precision.
KEY_REPRESENTATION_USD = Decimal("0.00000000000001")


def normalized_billing(raw: Billing) -> Billing:
    remaining = raw.key_limit_usd - raw.key_usage_usd
    if remaining < 0 or abs(raw.key_remaining_usd - remaining) > KEY_REPRESENTATION_USD:
        raise CollectionBlocked(BALANCE_ERROR)
    return raw.model_copy(update={"key_remaining_usd": remaining})


class PrecisionClient(LiveClient):
    """Keep the observed billing record and give the existing guards a canonical view."""

    def __init__(self, client: LiveClient, record: Callable[[Billing], None]) -> None:
        self.client = client
        self.source = client.source
        self.record = record

    def _request(
        self, path: str, *, body: bytes | None = None, authenticated: bool = True
    ) -> dict[str, object]:
        return self.client._request(path, body=body, authenticated=authenticated)

    def billing(self) -> Billing:
        raw = self.client.billing()
        self.record(raw)
        return normalized_billing(raw)


class Proposal(Contract):
    schema_version: Literal["m17-request-56-proposal-1"] = "m17-request-56-proposal-1"
    approval_status: Literal["approval_pending"] = "approval_pending"
    review_status: Literal["review_pending"] = "review_pending"
    source: Source
    launcher_sha256: Digest
    plan_sha256: Digest
    parent_journal_sha256: Digest = PARENT_JOURNAL
    parent_summary_sha256: Digest = PARENT_SUMMARY
    parent_proposal_sha256: Digest = PARENT_PACKET
    billing_audit_sha256: Digest = AUDIT_SHA
    key_representation_tolerance_usd: Money = KEY_REPRESENTATION_USD
    route: RouteEvidence
    run_id: Digest
    anchor_receipt: Receipt
    observed_billing: Billing
    preserved_actions: int
    next_physical: int
    active_assignment_id: Digest
    next_logical: int
    request_sha256: Digest
    request_bytes: int
    settled_usd: Money
    held_usd: Money
    cumulative_cap_usd: Money = CAP
    remaining_cap_usd: Money
    reserve_usd: Money


@dataclass
class Recovery:
    proposal: Proposal
    state: ReplayState


def _archived_billing(report: Report, launch: Launch) -> Billing:
    raw = _read(ROOT / "phase-a-request-51-post-stop-billing.json")
    if digest(raw) != AUDIT_SHA:
        raise PackError("The request 55 receipt and billing audit digest changed.")
    audit = json.loads(raw)
    baseline = Billing.model_validate_json(json.dumps(audit["launch_billing"]))
    first, second = audit["closing_samples"]
    closing = Billing.model_validate_json(json.dumps(second["billing"]))
    delta = report.settled_usd - Decimal("0.254896112")
    earlier = datetime.fromisoformat(first["checked_at"])
    later = datetime.fromisoformat(second["checked_at"])
    receipts = audit["independent_receipts"]
    if (
        (audit["journal_sha256"], audit["summary_sha256"]) != (PARENT_JOURNAL, PARENT_SUMMARY)
        or audit["paid_calls"] != 0
        or audit["review_status"] != "review_pending"
        or baseline != launch.preflight.after
        or Billing.model_validate_json(json.dumps(first["billing"])) != closing
        or (later - earlier).total_seconds() < 4
        or len(receipts) != 5
        or {
            row["physical"]: Generation.model_validate_json(json.dumps(row["receipt"]))
            for row in receipts
        }
        != {
            item.physical: item.settlement.generation
            for row in report.trace
            for item in row.entries
            if item.physical > 50 and item.settlement is not None
        }
        or Decimal(audit["cumulative_study_spend_usd"]) != report.settled_usd
        or Decimal(audit["new_segment_settled_usd"]) != delta
        or matched_billing(baseline, closing, delta)
        or not matched_billing(normalized_billing(baseline), normalized_billing(closing), delta)
    ):
        raise PackError("The pinned audit does not reconcile the five retained receipts.")
    return closing


def _recover(
    plan: Plan, cases: dict[str, Case], launch: Launch, state: ReplayState, observed: Billing
) -> Recovery:
    last = state.last
    if (
        not state.closed
        or (state.physical, state.dispatches, state.logical, len(state.seen)) != (STOP,) * 4
        or state.held != 0
        or not 0 < state.settled < CAP
        or last is None
        or last.physical != STOP
        or last.failure != STOP_REASON
        or last.settlement is None
        or last.settlement.cancelled
        or last.step_sha256 is None
        or not last.billing_samples
        or normalized_billing(last.billing_samples[-1]) != normalized_billing(observed)
        or state.position >= 24
    ):
        raise PackError("Request 56 requires the exact settled request 55 replay.")
    row = plan.ordered[state.position]
    worker = _worker(state, cases, launch, row)
    body = worker.request(plan)
    state.reconciled = state.settled
    state.closed = False
    state.last = None
    return Recovery(
        Proposal(
            source=launch.source,
            launcher_sha256=digest(_read(Path(__file__))),
            plan_sha256=plan.sha256,
            route=expected_route(plan),
            run_id=launch.run_id,
            anchor_receipt=last.settlement,
            observed_billing=observed,
            preserved_actions=state.logical,
            next_physical=state.physical + 1,
            active_assignment_id=row.assignment_id,
            next_logical=len(worker.steps) + 1,
            request_sha256=digest(body),
            request_bytes=len(body),
            settled_usd=state.settled,
            held_usd=state.held,
            remaining_cap_usd=CAP - state.settled,
            reserve_usd=plan.historical_request_reserve_usd,
        ),
        state,
    )


def prepare(plan: Plan, cases: dict[str, Case]) -> Recovery:
    prior = request51.prepare(plan, cases)
    packet = _read(request51.PACKET / "proposal.json")
    if digest(packet) != PARENT_PACKET or encode(prior.proposal) != packet:
        raise PackError("The request 51 proposal differs from independent replay.")
    report = request51.verify_segment(plan, cases, prior)
    saved = _read(request51.TARGET / "summary.json")
    sha, metadata, _ = _read_segment(request51.TARGET)
    if (
        sha != report.journal_sha256
        or sha != PARENT_JOURNAL
        or digest(saved) != PARENT_SUMMARY
        or saved != encode(report)
        or report.ending.reason != STOP_REASON
        or report.account_reconciled
    ):
        raise PackError("The request 51 parent differs from its verified precision stop.")
    launch = Launch.model_validate_json(metadata["launch"])
    return _recover(plan, cases, launch, prior.state, _archived_billing(report, launch))


def _bind(
    plan: Plan, proposal: Proposal, offer: Preflight, receipt: Receipt, wire: list[Billing]
) -> tuple[Launch, request51.Link]:
    verify_preflight(plan, offer, prior=proposal.settled_usd)
    if (
        offer.source != proposal.source
        or offer.route != proposal.route
        or offer.after != normalized_billing(proposal.observed_billing)
        or receipt != proposal.anchor_receipt
        or len(wire) != 3
        or [normalized_billing(s) for s in wire] != [offer.before, offer.after, offer.after]
        or any(s.key_remaining_usd < proposal.remaining_cap_usd for s in wire)
    ):
        raise CollectionBlocked("Fresh route, receipt, billing or conservative headroom disagrees.")
    return Launch(
        source=offer.source,
        preflight=offer,
        preflight_sha256=digest(encode(offer)),
        run_id=proposal.run_id,
    ), request51.Link(
        proposal_sha256=digest(encode(proposal)),
        parent_journal_sha256=proposal.parent_journal_sha256,
        next_request_sha256=proposal.request_sha256,
        fresh_receipt=receipt,
    )


def _require_approval(proposal_sha: str | None) -> None:
    if proposal_sha is None or approval.APPROVED_REQUEST56_SHA256 != proposal_sha:
        raise CollectionBlocked("Owner approval for the exact request 56 proposal is pending.")


def _collect(
    plan: Plan,
    cases: dict[str, Case],
    recovered: Recovery,
    client: LiveClient,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
) -> None:
    proposal = recovered.proposal
    if proposal.source == "openrouter_model_episode":
        _require_approval(digest(encode(proposal)))
    wire: list[Billing] = []
    transport = PrecisionClient(client, wire.append)
    offer = preflight(plan, transport, prior=proposal.settled_usd)
    raw = client._request(
        "/generation?" + urlencode({"id": proposal.anchor_receipt.generation.meter.generation})
    )
    data = raw.get("data")
    if not isinstance(data, dict) or data.get("cancelled") is not False:
        raise CollectionBlocked("The fresh receipt must confirm an uncancelled request 55.")
    transport.billing()
    run, link = _bind(plan, proposal, offer, Receipt(generation=generation_from(raw)), wire)
    if not 0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120:
        raise CollectionBlocked("The request 56 preflight expired.")
    with _db(TARGET, fresh=True) as db:
        with db:
            db.execute("CREATE TABLE billing_wire (seq INTEGER PRIMARY KEY, body BLOB NOT NULL)")
            db.executemany(
                "INSERT INTO billing_wire(body) VALUES (?)", [(encode(s),) for s in wire]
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


def _verify_wire(wire: list[Billing], turns: list[Turn], end: Ending | None) -> None:
    recorded = [s for turn in turns for s in turn.billing_samples]
    extras = wire[len(recorded) :]
    if (
        len(wire) < len(recorded)
        or [normalized_billing(s) for s in wire[: len(recorded)]] != recorded
    ):
        raise PackError("Recorded billing samples disagree with the raw provider evidence.")
    if not extras and (end is None or end.reason != BALANCE_ERROR):
        return
    if len(extras) == 1 and turns and turns[-1].settlement is not None:
        if end is None:
            return  # A crash can occur between writing the raw sample and advancing the turn.
        if end.reason == BALANCE_ERROR:
            try:
                normalized_billing(extras[0])
            except CollectionBlocked:
                return
    raise PackError("The raw billing evidence does not support the recorded stop.")


def verify_segment(plan: Plan, cases: dict[str, Case], recovered: Recovery) -> Report:
    sha, meta, rows = _read_segment(TARGET)
    if not {"launch", "link"} <= meta.keys() <= {"launch", "link", "end"}:
        raise PackError("The request 56 journal has no verified link.")
    run = Launch.model_validate_json(meta["launch"])
    link = request51.Link.model_validate_json(meta["link"])
    end = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    with _db(TARGET, readonly=True) as db:
        raw = db.execute("SELECT seq, body FROM billing_wire ORDER BY seq").fetchall()
    wire = [Billing.model_validate_json(body) for _, body in raw]
    if (
        digest(_read(TARGET / JOURNAL)) != sha
        or any(
            seq != i or body != encode(s)
            for i, ((seq, body), s) in enumerate(zip(raw, wire, strict=True), 1)
        )
        or encode(run) != meta["launch"]
        or encode(link) != meta["link"]
        or (end is not None and encode(end) != meta["end"])
        or (run, link)
        != _bind(plan, recovered.proposal, run.preflight, link.fresh_receipt, wire[:3])
    ):
        raise PackError("The request 56 journal differs from the verified link.")
    _verify_wire(wire[3:], [Turn.model_validate_json(body) for _, body in rows], end)
    _scan(plan, cases, run, rows, recovered.state, first_request_sha256=link.next_request_sha256)
    return _report(plan, run, sha, recovered.state, end, prior=recovered.proposal.settled_usd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "check", "resume", "verify"))
    parser.add_argument("--approved-sha256")
    args = parser.parse_args()
    try:
        if args.mode == "resume":
            _require_approval(args.approved_sha256)
            if TARGET.exists():
                raise PackError("The request 56 continuation already has a local journal.")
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
            raise PackError("The saved request 56 proposal differs from exact replay.")
        if args.mode in ("prepare", "check"):
            print(
                f"Offline request 56 · {recovered.state.logical} applied actions · proposal {sha}"
            )
            return 0
        if args.mode == "resume":
            _require_approval(sha)
            _collect(plan, cases, recovered, LiveClient(os.environ.get("OPENROUTER_API_KEY", "")))
            recovered = prepare(plan, cases)
        report = verify_segment(plan, cases, recovered)
        path = TARGET / "summary.json"
        if args.mode == "resume":
            with path.open("xb") as out:
                out.write(encode(report))
        elif path.is_file() and _read(path) != encode(report):
            raise PackError("The request 56 summary differs from independent replay.")
        print(f"Request 56 segment {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 56 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
