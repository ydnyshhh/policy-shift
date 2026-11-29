"""Qualify the M17.1 request 199 continuation against reconciled billing evidence."""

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

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import JOURNAL, Money, Receipt, _db, _meta
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import approval, request56, request169, request169_attributed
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

TARGET = ROOT / "phase-a-from-request-199"
PACKET = ROOT / "phase-a-request-199-proposal"
STOP = 198
STOP_REASON = "unattributed_usage_or_billing_change"
PARENT_JOURNAL = "d1aec37be6c71fbda1d347c0c942ef62e4d42078b2343abaf2e6e9b34c64c936"
PARENT_SUMMARY = "684c35ec2f35a257a9c798b5f5f9339d2bafc39627216698d0c58f798d60941e"
PARENT_PACKET = "ffeb6b430701053bd233a19a38c3c08028f455f88ad97a5fae0aabe8c3296610"
AUDIT_SHA = "49bc6d6b08fe7c65d6edb88da11848a3e185f50867602cdd9f5a7f98ef7ce27f"
ATTRIBUTION_SHA = "719fc5407cb5d1ce77e8907e04cf30869219d48dae01769c7e48dea12994665c"


class CounterProbe(Contract):
    schema_version: Literal["m17-request199-counter-1"]
    paid_calls: Literal[0]
    review_status: Literal["review_pending"]
    samples: tuple[Sample, Sample]


class Attribution(Contract):
    schema_version: Literal["m17-request199-billing-attribution-1"]
    review_status: Literal["review_pending"]
    paid_calls: Literal[0]
    prior_audit_sha256: Digest
    counter_probe_sha256: Digest
    activity_sha256: Digest
    outside_receipts: tuple[Row, ...]
    request_198_receipt: Generation
    samples: tuple[Sample, Sample]


class Proposal(Contract):
    schema_version: Literal["m17-request-199-proposal-1"] = "m17-request-199-proposal-1"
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
    known: set[str],
    archive: tuple[Sample, Sample],
    probe: CounterProbe,
    attribution: Attribution,
    csv: bytes,
) -> Billing:
    rows = {gid: ("project-key", item.meter.cost_usd) for gid, item in study.items()}
    outside = {r.generation_id: (r.key_label, r.cost_usd) for r in attribution.outside_receipts}
    first, _ = archive
    if (
        not outside
        or len(outside) != len(attribution.outside_receipts)
        or outside.keys() & (known | rows.keys())
        or any(
            r.provider != "Moonshot AI"
            or r.key_label != "project-key"
            or not 0 < r.cost_usd
            or not launch.preflight.checked_at <= r.created_at <= first.checked_at
            for r in attribution.outside_receipts
        )
        or attribution.activity_sha256 != digest(csv)
        or _export(csv) != rows | outside
    ):
        raise PackError("The Activity export does not itemize disjoint, verified charges.")
    all_samples = (*archive, *probe.samples, *attribution.samples)
    closing = all_samples[-1].billing
    expected = sum((v[1] for v in (rows | outside).values()), Decimal(0))
    if (
        any(s.billing != closing for s in all_samples)
        or any(
            (after.checked_at - before.checked_at).total_seconds() < 4
            for before, after in zip(all_samples[::2], all_samples[1::2], strict=True)
        )
        or any(
            after.checked_at < before.checked_at
            for before, after in zip(all_samples, all_samples[1:], strict=False)
        )
        or not matched_billing(
            normalized_billing(launch.preflight.after), normalized_billing(closing), expected
        )
    ):
        raise PackError("The receipts do not reconcile both stable billing counters.")
    return closing


def _archived_billing(
    launch: Launch, report: Report, state: ReplayState
) -> tuple[Billing, Decimal]:
    audit_raw = _read(ROOT / "phase-a-request-169-post-stop-billing.json")
    attribution_raw = _read(ROOT / "phase-a-request-199-attribution.json")
    probe_raw = _read(ROOT / "phase-a-request-199-counter.json")
    csv = _read(ROOT / "phase-a-request-199-activity.csv")
    if digest(audit_raw) != AUDIT_SHA or digest(attribution_raw) != ATTRIBUTION_SHA:
        raise PackError("The request 198 audit or attribution digest changed.")
    evidence = Attribution.model_validate_json(attribution_raw)
    probe = CounterProbe.model_validate_json(probe_raw)
    audit = json.loads(audit_raw)
    by_number = {
        item.physical: item.settlement.generation
        for trace in report.trace
        for item in trace.entries
        if item.physical >= 169 and item.settlement is not None
    }
    study_total = sum((r.meter.cost_usd for r in by_number.values()), Decimal(0))
    outside = sum((r.cost_usd for r in evidence.outside_receipts), Decimal(0))
    last_at_stop = Billing.model_validate_json(
        json.dumps(audit["retained_stop_billing_samples"][-1])
    )
    first_outside = min(evidence.outside_receipts, key=lambda r: (r.created_at, r.generation_id))
    if (
        (audit["journal_sha256"], audit["summary_sha256"]) != (PARENT_JOURNAL, PARENT_SUMMARY)
        or audit["paid_calls_after_stop"] != 0
        or evidence.prior_audit_sha256 != AUDIT_SHA
        or evidence.counter_probe_sha256 != digest(probe_raw)
        or launch.preflight.after
        != Billing.model_validate_json(json.dumps(audit["launch_billing"]))
        or set(by_number) != set(range(169, STOP + 1))
        or len(audit["independent_receipts"]) != len(by_number)
        or {
            item["physical"]: Generation.model_validate_json(json.dumps(item["receipt"]))
            for item in audit["independent_receipts"]
        }
        != by_number
        or evidence.request_198_receipt != by_number[STOP]
        or len(evidence.outside_receipts) != 9
        or Decimal(audit["new_segment_study_usd"]) != study_total
        or Decimal(audit["cumulative_study_usd"]) != report.settled_usd
        or Decimal(audit["key_residual_usd"]) != outside
        or Decimal(audit["account_residual_usd"]) != outside
        or outside != Decimal("0.030719400")
        or last_at_stop.account_usage_usd - launch.preflight.after.account_usage_usd - study_total
        != first_outside.cost_usd
    ):
        raise PackError("The archive does not bind the request 198 study receipts and billing gap.")
    study = {r.meter.generation: r for r in by_number.values()}
    known = (
        state.seen
        | set(_export(_read(request169_attributed.CSV)))
        | set(_export(_read(ROOT / "phase-a-request-169-activity.csv")))
    )
    first, second = (Sample.model_validate_json(json.dumps(s)) for s in audit["closing_samples"])
    return reconcile(launch, study, known, (first, second), probe, evidence, csv), outside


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
        or closing.account_usage_usd < last.billing_samples[-1].account_usage_usd
        or state.position >= 24
    ):
        raise PackError("Request 169 requires the verified, already-applied request 198 prefix.")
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
    parent = request169_attributed.prepare(plan, cases)
    packet = _read(request169_attributed.PACKET / "proposal.json")
    if digest(packet) != PARENT_PACKET or encode(parent.proposal) != packet:
        raise PackError("The attributed request 169 proposal differs from independent replay.")
    report = request169.verify_segment(plan, cases, parent)
    summary = _read(request169.TARGET / "summary.json")
    sha, meta, _ = _read_segment(request169.TARGET)
    if (
        sha != report.journal_sha256
        or sha != PARENT_JOURNAL
        or digest(summary) != PARENT_SUMMARY
        or summary != encode(report)
        or report.source != "openrouter_model_episode"
        or report.ending.reason != STOP_REASON
    ):
        raise PackError("The request 169 segment differs from its verified stop.")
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
    if proposal_sha is None or approval.APPROVED_REQUEST199_SHA256 != proposal_sha:
        raise CollectionBlocked("Owner approval for the exact request 199 proposal is pending.")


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
        raise CollectionBlocked("The fresh receipt must confirm an uncancelled request 198.")
    transport.billing()
    run, link = _bind(plan, proposal, offer, Receipt(generation=generation_from(raw)), wire)
    if not 0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120:
        raise CollectionBlocked("The request 199 preflight expired.")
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
        raise PackError("The request 199 journal has no verified link.")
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
        raise PackError("The request 199 journal differs from the verified link.")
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
                raise PackError("The request 199 continuation already has a local journal.")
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
            raise PackError("The saved request 199 proposal differs from exact replay.")
        if args.mode in ("prepare", "check"):
            print(f"Offline request 199 · {recovered.state.logical} actions · proposal {sha}")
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
            raise PackError("The request 199 summary differs from independent replay.")
        print(f"Request 169 segment {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 169 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
