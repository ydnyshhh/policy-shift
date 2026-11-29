"""Qualify the M17.1 request 215 continuation against reconciled billing evidence."""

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
from policyshift.m17_live import approval, request56, request199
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

TARGET = ROOT / "phase-a-from-request-215"
PACKET = ROOT / "phase-a-request-215-proposal"
STOP = 214
STOP_REASON = "unattributed_usage_or_billing_change"
PARENT_JOURNAL = "0ec323baba14fac23facc53c287f6141ed7d5f93b6d729ec433bf0e91e58bab3"
PARENT_SUMMARY = "3b06054ae0a51de3738eeac7099e0a8987968442d207d452898a125ba682d486"
PARENT_PACKET = "f3de6e83945aca3669d6d5d16c41212aede886cf7be9f7715b7be5a36b893b38"
AUDIT_SHA = "211514ccf7ed2307e6388562c36888336782d7fdb5a8d12648fe36cae1c0e662"
ATTRIBUTION_SHA = "ee4c3874084b2ca2f66811092d7536458993ad8d4a6bb92fe469a0037a28dbf1"


class CounterProbe(Contract):
    schema_version: Literal["m17-request215-counter-1"]
    paid_calls: Literal[0]
    review_status: Literal["review_pending"]
    samples: tuple[Sample, Sample]


class ReceiptDetail(Contract):
    receipt: Row
    generation_time_ms: int | None
    latency_ms: int | None


class Attribution(Contract):
    schema_version: Literal["m17-request215-billing-attribution-1"]
    review_status: Literal["review_pending"]
    paid_calls: Literal[0]
    prior_audit_sha256: Digest
    counter_probe_sha256: Digest
    activity_sha256: Digest
    window_end: AwareDatetime
    outside_receipts: tuple[ReceiptDetail, ...]
    request_214_receipt: Generation
    samples: tuple[Sample, Sample]


class Proposal(Contract):
    schema_version: Literal["m17-request-215-proposal-1"] = "m17-request-215-proposal-1"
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
    archived_gap_usd: Money
    archived_compatible_subsets: int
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


@dataclass(frozen=True)
class Reconciled:
    billing: Billing
    outside_usd: Decimal
    archived_gap_usd: Decimal
    archived_compatible_subsets: int


def _compatible_subsets(costs: tuple[Decimal, ...], target: Decimal) -> int:
    # This checks arithmetic compatibility only. Creation time does not establish posting time.
    if not 0 < len(costs) <= 24 or target <= 0:
        raise PackError("The archived balance is outside the bounded receipt comparison.")
    counts = {Decimal(0): 1}
    for cost in costs:
        for amount, count in tuple(counts.items()):
            total = amount + cost
            if total <= target:
                counts[total] = counts.get(total, 0) + count
    return counts.get(target, 0)


def reconcile(
    launch: Launch,
    study: dict[str, Generation],
    known: set[str],
    archive: tuple[Sample, Sample],
    probe: CounterProbe,
    attribution: Attribution,
    csv: bytes,
) -> Reconciled:
    rows = {gid: ("project-key", item.meter.cost_usd) for gid, item in study.items()}
    external = tuple(detail.receipt for detail in attribution.outside_receipts)
    outside = {r.generation_id: (r.key_label, r.cost_usd) for r in external}
    if (
        not outside
        or len(outside) != len(external)
        or outside.keys() & (known | rows.keys())
        or any(
            r.provider != "Moonshot AI"
            or r.key_label != "project-key"
            or r.cost_usd <= 0
            or not launch.preflight.checked_at <= r.created_at <= attribution.window_end
            for r in external
        )
        or attribution.activity_sha256 != digest(csv)
        or _export(csv) != rows | outside
    ):
        raise PackError("The Activity export does not itemize disjoint, verified charges.")
    first, last = archive
    fresh_first, fresh_last = attribution.samples
    base = normalized_billing(launch.preflight.after)
    closing = normalized_billing(fresh_last.billing)
    archived = normalized_billing(last.billing)
    study_total = sum((r.meter.cost_usd for r in study.values()), Decimal(0))
    outside_usd = sum((r.cost_usd for r in external), Decimal(0))
    archived_gap = archived.account_usage_usd - base.account_usage_usd - study_total
    if (
        first.billing != last.billing
        or (last.checked_at - first.checked_at).total_seconds() < 4
        or not last.checked_at
        <= probe.samples[0].checked_at
        <= probe.samples[1].checked_at
        <= fresh_first.checked_at
        or attribution.window_end > fresh_first.checked_at
        or fresh_first.billing != fresh_last.billing
        or (fresh_last.checked_at - fresh_first.checked_at).total_seconds() < 4
        or any(
            not archived.key_usage_usd <= s.billing.key_usage_usd <= closing.key_usage_usd
            or not archived.account_usage_usd
            <= s.billing.account_usage_usd
            <= closing.account_usage_usd
            for s in probe.samples
        )
        or not matched_billing(base, archived, study_total + archived_gap)
        or not matched_billing(base, closing, study_total + outside_usd)
    ):
        raise PackError("The receipts do not reconcile both stable billing counters.")
    candidates = tuple(r.cost_usd for r in external if r.created_at <= first.checked_at)
    matches = _compatible_subsets(candidates, archived_gap)
    if not matches:
        raise PackError("The archived amount cannot be matched by eligible receipt values.")
    return Reconciled(fresh_last.billing, outside_usd, archived_gap, matches)


def _archived_billing(launch: Launch, report: Report, state: ReplayState) -> Reconciled:
    audit_raw = _read(ROOT / "phase-a-request-199-post-stop-billing.json")
    attribution_raw = _read(ROOT / "phase-a-request-215-attribution.json")
    probe_raw = _read(ROOT / "phase-a-request-215-counter.json")
    csv = _read(ROOT / "phase-a-request-215-activity.csv")
    if digest(audit_raw) != AUDIT_SHA or digest(attribution_raw) != ATTRIBUTION_SHA:
        raise PackError("The request 214 audit or attribution digest changed.")
    evidence = Attribution.model_validate_json(attribution_raw)
    probe = CounterProbe.model_validate_json(probe_raw)
    audit = json.loads(audit_raw)
    by_number = {
        item.physical: item.settlement.generation
        for trace in report.trace
        for item in trace.entries
        if item.physical >= 199 and item.settlement is not None
    }
    if (
        (audit["journal_sha256"], audit["summary_sha256"]) != (PARENT_JOURNAL, PARENT_SUMMARY)
        or audit["paid_calls_after_stop"] != 0
        or evidence.prior_audit_sha256 != AUDIT_SHA
        or evidence.counter_probe_sha256 != digest(probe_raw)
        or launch.preflight.after
        != Billing.model_validate_json(json.dumps(audit["launch_billing"]))
        or set(by_number) != set(range(199, STOP + 1))
        or len(audit["independent_receipts"]) != len(by_number)
        or {
            item["physical"]: Generation.model_validate_json(json.dumps(item["receipt"]))
            for item in audit["independent_receipts"]
        }
        != by_number
        or evidence.request_214_receipt != by_number[STOP]
        or Decimal(audit["new_segment_study_usd"])
        != sum(r.meter.cost_usd for r in by_number.values())
        or Decimal(audit["cumulative_study_usd"]) != report.settled_usd
    ):
        raise PackError("The archive does not bind the request 214 study receipts and billing gap.")
    study = {r.meter.generation: r for r in by_number.values()}
    known = state.seen | set(_export(_read(ROOT / "phase-a-request-199-activity.csv")))
    first, second = (Sample.model_validate_json(json.dumps(s)) for s in audit["closing_samples"])
    result = reconcile(launch, study, known, (first, second), probe, evidence, csv)
    if (
        len(evidence.outside_receipts) != 35
        or result.outside_usd != Decimal("0.121126800")
        or result.archived_gap_usd != Decimal("0.039511200")
        or result.archived_gap_usd != Decimal(audit["key_residual_usd"])
        or result.archived_gap_usd != Decimal(audit["account_residual_usd"])
    ):
        raise PackError("The proof disagrees with the archived or final billing total.")
    return result


def _recover(
    plan: Plan,
    cases: dict[str, Case],
    launch: Launch,
    state: ReplayState,
    reconciled: Reconciled,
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
        or reconciled.billing.account_usage_usd < last.billing_samples[-1].account_usage_usd
        or state.position >= 24
    ):
        raise PackError("Request 215 requires the verified, already-applied request 214 prefix.")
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
            observed_billing=reconciled.billing,
            outside_usd=reconciled.outside_usd,
            archived_gap_usd=reconciled.archived_gap_usd,
            archived_compatible_subsets=reconciled.archived_compatible_subsets,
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
    parent = request199.prepare(plan, cases)
    packet = _read(request199.PACKET / "proposal.json")
    if digest(packet) != PARENT_PACKET or encode(parent.proposal) != packet:
        raise PackError("The request 199 proposal differs from independent replay.")
    report = request199.verify_segment(plan, cases, parent)
    summary = _read(request199.TARGET / "summary.json")
    sha, meta, _ = _read_segment(request199.TARGET)
    if (
        sha != report.journal_sha256
        or sha != PARENT_JOURNAL
        or digest(summary) != PARENT_SUMMARY
        or summary != encode(report)
        or report.source != "openrouter_model_episode"
        or report.ending.reason != STOP_REASON
    ):
        raise PackError("The request 199 segment differs from its verified stop.")
    launch = Launch.model_validate_json(meta["launch"])
    return _recover(
        plan, cases, launch, parent.state, _archived_billing(launch, report, parent.state)
    )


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
    if proposal_sha is None or approval.APPROVED_REQUEST215_SHA256 != proposal_sha:
        raise CollectionBlocked("Owner approval for the exact request 215 proposal is pending.")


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
        raise CollectionBlocked("The fresh receipt must confirm an uncancelled request 214.")
    transport.billing()
    run, link = _bind(plan, proposal, offer, Receipt(generation=generation_from(raw)), wire)
    if not 0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120:
        raise CollectionBlocked("The request 215 preflight expired.")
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
        raise PackError("The request 215 journal has no verified link.")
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
        raise PackError("The request 215 journal differs from the verified link.")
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
                raise PackError("The request 215 continuation already has a local journal.")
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
            raise PackError("The saved request 215 proposal differs from exact replay.")
        if args.mode in ("prepare", "check"):
            print(f"Offline request 215 · {recovered.state.logical} actions · proposal {sha}")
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
            raise PackError("The request 215 summary differs from independent replay.")
        print(f"Request 215 segment {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 215 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
