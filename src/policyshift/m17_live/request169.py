"""Qualify the M17.1 request 169 continuation against reconciled billing evidence."""

import argparse
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import Literal
from urllib.parse import urlencode

from pydantic import AwareDatetime

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import JOURNAL, Money, Receipt, _db, _meta
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import approval, request56, request56_attributed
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
from policyshift.m17_live.request11_resume import Row, _export
from policyshift.m17_live.request51 import Link
from policyshift.m17_live.request56 import PrecisionClient, normalized_billing
from policyshift.m17_live.request56_attributed import Sample
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study_live.settlement import Generation, generation_from

TARGET = ROOT / "phase-a-from-request-169"
PACKET = ROOT / "phase-a-request-169-proposal"
STOP = 168
STOP_REASON = "unattributed_usage_or_billing_change"
PARENT_JOURNAL = "14de58eb81cf51b9f22ffceee288ff2628d3af9c3386f9f5b4307ef0719a4b59"
PARENT_SUMMARY = "854f188bb6c888d799d545b319938ec84f3b5fa48141e965df73d992fa05eb5f"
PARENT_PACKET = "3accf980149f1716a19c9c5160ddbb88ecd960398001d5c7f3249a9e77c888fe"
AUDIT_SHA = "a9243a47f017953dbd2d3553b0b21fb0c00e0a7229c1c01905088699fec89a51"
ATTRIBUTION_SHA = "bb9840df3ece57de8ad4699e5efc72120618494ae7a3573a877c5f74d9d30a23"


class CounterProbe(Contract):
    schema_version: Literal["m17-request169-read-only-counter-1"]
    paid_calls: Literal[0]
    review_status: Literal["review_pending"]
    samples: tuple[Sample, Sample]


class Attribution(Contract):
    schema_version: Literal["m17-request169-billing-evidence-1"]
    review_status: Literal["review_pending"]
    paid_calls: Literal[0]
    checked_at: AwareDatetime
    prior_audit_sha256: Digest
    counter_probe_sha256: Digest
    activity_csv_sha256: Digest
    outside_receipt: Row
    request_168_receipt: Generation
    confirming_billing: Billing


class Proposal(Contract):
    schema_version: Literal["m17-request-169-proposal-1"] = "m17-request-169-proposal-1"
    approval_status: Literal["approval_pending"] = "approval_pending"
    review_status: Literal["review_pending"] = "review_pending"
    source: Source
    launcher_sha256: Digest
    plan_sha256: Digest
    parent_journal_sha256: Digest = PARENT_JOURNAL
    parent_summary_sha256: Digest = PARENT_SUMMARY
    parent_proposal_sha256: Digest = PARENT_PACKET
    billing_audit_sha256: Digest = AUDIT_SHA
    billing_attribution_sha256: Digest = ATTRIBUTION_SHA
    route: RouteEvidence
    run_id: Digest
    anchor_receipt: Receipt
    observed_billing: Billing
    outside_usd: Money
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


def reconcile(
    launch: Launch,
    study: dict[str, Generation],
    historical: set[str],
    audit: tuple[Sample, Sample],
    probe: CounterProbe,
    evidence: Attribution,
    csv: bytes,
) -> Billing:
    first, second = audit
    fresh_first, fresh_second = probe.samples
    outside = evidence.outside_receipt
    rows = {gid: ("project-key", r.meter.cost_usd) for gid, r in study.items()}
    if (
        outside.provider != "Moonshot AI"
        or outside.key_label != "project-key"
        or outside.generation_id in historical
        or outside.generation_id in rows
        or not launch.preflight.checked_at <= outside.created_at <= first.checked_at
        or evidence.activity_csv_sha256 != digest(csv)
        or _export(csv) != rows | {outside.generation_id: (outside.key_label, outside.cost_usd)}
    ):
        raise PackError("The Activity rows do not identify a separate outside-study charge.")
    expected = sum((g.meter.cost_usd for g in study.values()), outside.cost_usd)
    if (
        first.billing != second.billing
        or (second.checked_at - first.checked_at).total_seconds() < 4
        or fresh_first.checked_at < second.checked_at
        or (fresh_second.checked_at - fresh_first.checked_at).total_seconds() < 4
        or evidence.checked_at < fresh_second.checked_at
        or fresh_first.billing != fresh_second.billing
        or fresh_second.billing != evidence.confirming_billing
        or normalized_billing(second.billing) != normalized_billing(evidence.confirming_billing)
        or not matched_billing(
            normalized_billing(launch.preflight.after),
            normalized_billing(evidence.confirming_billing),
            expected,
        )
    ):
        raise PackError("The receipts do not reconcile both stable billing counters.")
    return evidence.confirming_billing


def _archived_billing(
    launch: Launch, report: Report, state: ReplayState
) -> tuple[Billing, Decimal]:
    audit_raw = _read(ROOT / "phase-a-request-56-post-stop-billing.json")
    proof_raw = _read(ROOT / "phase-a-request-169-attribution.json")
    probe_raw = _read(ROOT / "phase-a-request-169-counter.json")
    csv = _read(ROOT / "phase-a-request-169-activity.csv")
    if digest(audit_raw) != AUDIT_SHA or digest(proof_raw) != ATTRIBUTION_SHA:
        raise PackError("The request 168 audit or attribution digest changed.")
    audit = json.loads(audit_raw)
    evidence = Attribution.model_validate_json(proof_raw)
    counters = CounterProbe.model_validate_json(probe_raw)
    study_by_physical = {
        item.physical: item.settlement.generation
        for trace in report.trace
        for item in trace.entries
        if item.physical >= 56 and item.settlement is not None
    }
    outside = evidence.outside_receipt.cost_usd
    if (
        (audit["journal_sha256"], audit["summary_sha256"]) != (PARENT_JOURNAL, PARENT_SUMMARY)
        or audit["paid_calls_after_stop"] != 0
        or evidence.prior_audit_sha256 != AUDIT_SHA
        or evidence.counter_probe_sha256 != digest(probe_raw)
        or launch.preflight.after
        != Billing.model_validate_json(json.dumps(audit["launch_billing"]))
        or set(study_by_physical) != set(range(56, STOP + 1))
        or len(audit["independent_receipts"]) != len(study_by_physical)
        or {
            row["physical"]: Generation.model_validate_json(json.dumps(row["receipt"]))
            for row in audit["independent_receipts"]
        }
        != study_by_physical
        or evidence.request_168_receipt != study_by_physical[STOP]
        or Decimal(audit["cumulative_study_usd"]) != report.settled_usd
        or Decimal(audit["key_residual_usd"]) != outside
        or Decimal(audit["account_residual_usd"]) != outside
        or outside != Decimal("0.003690000")
    ):
        raise PackError("The archive does not bind the request 168 study receipts and billing gap.")
    study = {r.meter.generation: r for r in study_by_physical.values()}
    historical = state.seen | set(_export(_read(request56_attributed.CSV)))
    first, second = (Sample.model_validate_json(json.dumps(s)) for s in audit["closing_samples"])
    return reconcile(launch, study, historical, (first, second), counters, evidence, csv), outside


def _recover(
    plan: Plan,
    cases: dict[str, Case],
    launch: Launch,
    state: ReplayState,
    closing: Billing,
    outside: Decimal,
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
        or state.reconciled != state.settled - last.settlement.generation.meter.cost_usd
        or not last.billing_samples
        or closing.account_usage_usd != last.billing_samples[-1].account_usage_usd
        or state.position >= 24
    ):
        raise PackError("Request 169 requires the verified, already-applied request 168 prefix.")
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
            observed_billing=closing,
            outside_usd=outside,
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
    parent = request56_attributed.prepare(plan, cases)
    packet = _read(request56_attributed.PACKET / "proposal.json")
    if digest(packet) != PARENT_PACKET or encode(parent.proposal) != packet:
        raise PackError("The attributed request 56 proposal differs from independent replay.")
    report = request56.verify_segment(plan, cases, parent)
    summary = _read(request56.TARGET / "summary.json")
    sha, meta, _ = _read_segment(request56.TARGET)
    if (
        sha != report.journal_sha256
        or sha != PARENT_JOURNAL
        or digest(summary) != PARENT_SUMMARY
        or summary != encode(report)
        or report.source != "openrouter_model_episode"
        or report.ending.reason != STOP_REASON
    ):
        raise PackError("The request 56 segment differs from its verified stop.")
    launch = Launch.model_validate_json(meta["launch"])
    closing, outside = _archived_billing(launch, report, parent.state)
    return _recover(plan, cases, launch, parent.state, closing, outside)


def _bind(
    plan: Plan, proposal: Proposal, offer: Preflight, receipt: Receipt, wire: list[Billing]
) -> tuple[Launch, Link]:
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
    ), Link(
        proposal_sha256=digest(encode(proposal)),
        parent_journal_sha256=proposal.parent_journal_sha256,
        next_request_sha256=proposal.request_sha256,
        fresh_receipt=receipt,
    )


def _require_approval(proposal_sha: str | None) -> None:
    if proposal_sha is None or approval.APPROVED_REQUEST169_SHA256 != proposal_sha:
        raise CollectionBlocked("Owner approval for the exact request 169 proposal is pending.")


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
        raise CollectionBlocked("The fresh receipt must confirm an uncancelled request 168.")
    transport.billing()
    run, link = _bind(plan, proposal, offer, Receipt(generation=generation_from(raw)), wire)
    if not 0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120:
        raise CollectionBlocked("The request 169 preflight expired.")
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


def verify_segment(plan: Plan, cases: dict[str, Case], recovered: Recovery) -> Report:
    sha, meta, rows = _read_segment(TARGET)
    if not {"launch", "link"} <= meta.keys() <= {"launch", "link", "end"}:
        raise PackError("The request 169 journal has no verified link.")
    run = Launch.model_validate_json(meta["launch"])
    link = Link.model_validate_json(meta["link"])
    end = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    with _db(TARGET, readonly=True) as db:
        raw = db.execute("SELECT seq, body FROM billing_wire ORDER BY seq").fetchall()
    wire = [Billing.model_validate_json(body) for _, body in raw]
    if (
        digest(_read(TARGET / JOURNAL)) != sha
        or [row[0] for row in raw] != list(range(1, len(wire) + 1))
        or [row[1] for row in raw] != [encode(s) for s in wire]
        or encode(run) != meta["launch"]
        or encode(link) != meta["link"]
        or (end is not None and encode(end) != meta["end"])
        or (run, link)
        != _bind(plan, recovered.proposal, run.preflight, link.fresh_receipt, wire[:3])
    ):
        raise PackError("The request 169 journal differs from the verified link.")
    request56._verify_wire(wire[3:], [Turn.model_validate_json(body) for _, body in rows], end)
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
                raise PackError("The request 169 continuation already has a local journal.")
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
            raise PackError("The saved request 169 proposal differs from exact replay.")
        if args.mode in ("prepare", "check"):
            print(f"Offline request 169 · {recovered.state.logical} actions · proposal {sha}")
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
            raise PackError("The request 169 summary differs from independent replay.")
        print(f"Request 169 segment {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 169 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
