"""Recover the exact M17.1 prefix and qualify the request 51 continuation."""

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
from policyshift.m17.journal import Money, Receipt, _db, _meta, _with_receipt
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import approval
from policyshift.m17_live import request11_resume as previous
from policyshift.m17_live.collection import (
    Clock,
    Ending,
    Launch,
    Pause,
    ReplayState,
    Report,
    Turn,
    _drive,
    _fits,
    _read_segment,
    _report,
    _scan,
    _settlement,
    _worker,
)
from policyshift.m17_live.continuation import ROOT
from policyshift.m17_live.preflight import (
    CAP,
    MAX_REQUESTS,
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

TARGET = ROOT / "phase-a-from-request-51"
PACKET = ROOT / "phase-a-request-51-proposal"
STOP = 50
PARENT_JOURNAL = "c6871e172f14602598ef94046ab027cdab470f1ad6a79d2f956d9d9d2830eb7a"
PARENT_SUMMARY = "f92ea80a8ee230cebb255edc13374637377897e2cd88d9352f4ab6e06f932a0a"
PARENT_PACKET = "d0ce8650423de7f902cbcc369aec1a3c8b17655f65b28eee2e2165e87e03ed6c"
AUDIT_SHA = "6dc7bf350f89dd55b3b262455785c51e200ebce6b7565da7b7b752f34ccb5804"
CSV_SHA = "721c32f37570fc2a4e7020cda174c3260fedfa22f01db61f3fe08e5351bb5cfb"
BILLING_SHA = "5f6179fcbfc989bfd8109c1f822d9e5762d684f8bba2b9b83aa01c682d3f7597"


class Proposal(Contract):
    schema_version: Literal["m17-request-51-proposal-1"] = "m17-request-51-proposal-1"
    approval_status: Literal["approval_pending"] = "approval_pending"
    review_status: Literal["review_pending"] = "review_pending"
    source: Source
    plan_sha256: Digest
    launcher_sha256: Digest
    parent_journal_sha256: Digest = PARENT_JOURNAL
    parent_summary_sha256: Digest = PARENT_SUMMARY
    parent_packet_sha256: Digest = PARENT_PACKET
    billing_audit_sha256: Digest = AUDIT_SHA
    billing_reconciliation_sha256: Digest = BILLING_SHA
    activity_csv_sha256: Digest = CSV_SHA
    run_id: Digest
    route: RouteEvidence
    billing: Billing
    late_receipt: Receipt
    late_step_sha256: Digest
    late_result_code: str
    previously_applied: int
    recovered_actions: int
    next_physical: int
    active_assignment_id: Digest
    next_logical: int
    request_sha256: Digest
    request_bytes: int
    maximum_additional_requests: int
    settled_usd: Money
    held_usd: Money
    cumulative_cap_usd: Money = CAP
    remaining_cap_usd: Money
    reserve_usd: Money


class Link(Contract):
    proposal_sha256: Digest
    parent_journal_sha256: Digest
    next_request_sha256: Digest
    fresh_receipt: Receipt


@dataclass
class Recovery:
    proposal: Proposal
    state: ReplayState


def _archived_billing(report: Report, baseline: Billing) -> tuple[Receipt, Billing]:
    audit_raw = _read(ROOT / "phase-a-request-11-post-stop-billing.json")
    csv_raw = _read(ROOT / "phase-a-request-11-post-stop-activity-fixed-window.csv")
    proof_raw = _read(ROOT / "phase-a-request-11-post-stop-reconciliation.json")
    if tuple(map(digest, (audit_raw, csv_raw, proof_raw))) != (AUDIT_SHA, CSV_SHA, BILLING_SHA):
        raise PackError("Archived request 50 evidence differs from its pinned digests.")
    audit, proof = json.loads(audit_raw), json.loads(proof_raw)
    if (
        (audit["journal_sha256"], audit["summary_sha256"]) != (PARENT_JOURNAL, PARENT_SUMMARY)
        or (proof["billing_audit_sha256"], proof["fixed_activity_csv_sha256"])
        != (AUDIT_SHA, CSV_SHA)
        or audit["paid_calls"] != 0
        or proof["paid_calls"] != 0
        or proof["review_status"] != "review_pending"
        or Billing.model_validate_json(json.dumps(proof["launch_counter"])) != baseline
        or Decimal(audit["journal_cumulative_usd"]) != report.settled_usd
        or Decimal(audit["journal_hold_usd"]) != report.held_usd
    ):
        raise PackError("Archived billing evidence is not bound to the stopped segment.")
    settled = {
        entry.physical: entry.settlement.generation
        for row in report.trace
        for entry in row.entries
        if entry.physical > 10 and entry.settlement is not None
    }
    study = {}
    for row in (
        *audit["independently_checked_segment_receipts"],
        audit["terminal_receipt_checks"][-1],
    ):
        physical = row["physical"]
        generation = Generation.model_validate_json(json.dumps(row["receipt"]))
        if (
            row["status"] != "matched"
            or row["cancelled"] is not False
            or physical in study
            or (physical != STOP and settled.get(physical) != generation)
        ):
            raise PackError("An archived study receipt disagrees with its journal row.")
        study[physical] = generation
    if set(study) != set(range(11, STOP + 1)):
        raise PackError("The archives must account for every dispatch in requests 11–50.")
    outside_rows = proof["outside_study_receipts"]
    outside = {
        row["generation_id"]: (row["api_key_label"], Decimal(row["cost_usd"]))
        for row in outside_rows
    }
    study_rows = {r.meter.generation: ("project-key", r.meter.cost_usd) for r in study.values()}
    first, second = proof["closing_samples"]
    first_counter = Billing.model_validate_json(json.dumps(first["billing"]))
    counter = Billing.model_validate_json(json.dumps(second["billing"]))
    elapsed = datetime.fromisoformat(second["checked_at"]) - datetime.fromisoformat(
        first["checked_at"]
    )
    study_cost = sum((r.meter.cost_usd for r in study.values()), Decimal(0))
    outside_cost = sum((cost for _, cost in outside.values()), Decimal(0))
    if (
        len(study_rows) != len(study)
        or len(outside) != len(outside_rows)
        or set(outside) & set(study_rows)
        or any(
            r["provider"] != "Moonshot AI" or r["api_key_label"] != "project-key"
            for r in outside_rows
        )
        or previous._export(csv_raw) != study_rows | outside
        or first_counter != counter
        or elapsed.total_seconds() < 4
        or Decimal(proof["study_segment_usd"]) != study_cost
        or Decimal(proof["outside_study_usd"]) != outside_cost
        or not matched_billing(baseline, counter, study_cost + outside_cost)
        or Decimal(proof["unattributed_usd"]) != 0
    ):
        raise PackError("The archive does not balance the study and outside-study receipts.")
    late = study[STOP]
    if Decimal(proof["study_cumulative_usd"]) != report.settled_usd + late.meter.cost_usd:
        raise PackError("The late receipt does not agree with the cumulative study total.")
    return Receipt(generation=late), counter


def _restore(plan: Plan, state: ReplayState, receipt: Receipt) -> Turn:
    last = state.last
    if (
        not state.closed
        or state.physical != STOP
        or state.dispatches != STOP
        or state.logical != STOP - 1
        or len(state.seen) != STOP - 1
        or state.reconciled != state.settled
        or state.held != plan.historical_request_reserve_usd
        or last is None
        or last.failure != "generation_settlement_unavailable"
        or last.physical != STOP
        or not last.dispatched
        or last.response is None
        or last.settlement is not None
        or receipt.cancelled
        or not 0 <= state.settled + receipt.generation.meter.cost_usd < CAP
    ):
        raise PackError(
            "Recovery requires the exact unapplied request 50 and a valid late receipt."
        )
    worker = state.drivers[last.assignment_id]
    entries = state.grouped[last.assignment_id]
    if worker.frame.terminal or last.logical != len(worker.steps) + 1 or entries[-1] != last:
        raise PackError("Request 50 does not continue the replayed assignment.")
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
    prior = previous.prefix(plan, cases)
    parent_packet = _read(previous.PACKET / "packet.json")
    if digest(parent_packet) != PARENT_PACKET or encode(prior.packet) != parent_packet:
        raise PackError("The request 11 approval packet differs from its replay.")
    report = previous.verified_segment(plan, cases, prior, previous.TARGET)
    summary = _read(previous.TARGET / "summary.json")
    if (
        report.source != "openrouter_model_episode"
        or report.journal_sha256 != PARENT_JOURNAL
        or digest(summary) != PARENT_SUMMARY
        or summary != encode(report)
        or report.ending.reason != "generation_settlement_unavailable"
    ):
        raise PackError("The preserved request 11 segment differs from its verified stop.")
    sha, meta, _ = _read_segment(previous.TARGET)
    if sha != report.journal_sha256:
        raise PackError("The parent journal changed after replay.")
    launch = Launch.model_validate_json(meta["launch"])
    receipt, billing = _archived_billing(report, launch.preflight.after)
    return _recover(plan, cases, launch, prior.state, receipt, billing)


def _recover(
    plan: Plan,
    cases: dict[str, Case],
    launch: Launch,
    state: ReplayState,
    receipt: Receipt,
    billing: Billing,
) -> Recovery:
    prior_count = state.logical
    applied = _restore(plan, state, receipt)
    assert applied.step_sha256 is not None and applied.result_code is not None
    row = plan.ordered[state.position]
    worker = _worker(state, cases, launch, row)
    body = worker.request(plan)
    return Recovery(
        Proposal(
            source=launch.source,
            plan_sha256=plan.sha256,
            launcher_sha256=digest(_read(Path(__file__))),
            run_id=launch.run_id,
            route=expected_route(plan),
            billing=billing,
            late_receipt=receipt,
            late_step_sha256=applied.step_sha256,
            late_result_code=applied.result_code,
            previously_applied=prior_count,
            recovered_actions=state.logical,
            next_physical=state.physical + 1,
            active_assignment_id=row.assignment_id,
            next_logical=len(worker.steps) + 1,
            request_sha256=digest(body),
            request_bytes=len(body),
            maximum_additional_requests=MAX_REQUESTS - state.physical,
            settled_usd=state.settled,
            held_usd=state.held,
            remaining_cap_usd=CAP - state.settled,
            reserve_usd=plan.historical_request_reserve_usd,
        ),
        state,
    )


def _bind(
    plan: Plan, proposal: Proposal, offer: Preflight, receipt: Receipt
) -> tuple[Launch, Link]:
    verify_preflight(plan, offer, prior=proposal.settled_usd)
    if (
        offer.route != proposal.route
        or offer.source != proposal.source
        or offer.after != proposal.billing
        or receipt != proposal.late_receipt
        or not _fits(plan, offer.after, proposal.settled_usd, proposal.settled_usd)
    ):
        raise CollectionBlocked(
            "Fresh route, receipt or billing differs from the verified proposal."
        )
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
    offer = preflight(plan, client, prior=proposal.settled_usd)
    raw = client._request(
        "/generation?" + urlencode({"id": proposal.late_receipt.generation.meter.generation})
    )
    data = raw.get("data")
    if not isinstance(data, dict) or data.get("cancelled") is not False:
        raise CollectionBlocked("Fresh receipt does not confirm an uncancelled request 50.")
    run, link = _bind(plan, proposal, offer, Receipt(generation=generation_from(raw)))
    if client.billing() != offer.after or not (
        0 <= (datetime.now(UTC) - offer.checked_at).total_seconds() <= 120
    ):
        raise CollectionBlocked("Billing changed or the preflight expired before launch.")
    with _db(TARGET, fresh=True) as db:
        _meta(db, run, "launch")
        _meta(db, link, "link")
        end = _drive(
            db,
            plan,
            cases,
            client,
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
        raise PackError("The request 51 journal has no verified link.")
    run = Launch.model_validate_json(meta["launch"])
    link = Link.model_validate_json(meta["link"])
    end = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    if (
        encode(run) != meta["launch"]
        or encode(link) != meta["link"]
        or (end is not None and encode(end) != meta["end"])
        or (run, link) != _bind(plan, recovered.proposal, run.preflight, link.fresh_receipt)
    ):
        raise PackError("The request 51 journal differs from the verified link.")
    _scan(plan, cases, run, rows, recovered.state, first_request_sha256=link.next_request_sha256)
    return _report(plan, run, sha, recovered.state, end, prior=recovered.proposal.settled_usd)


def _require_approval(proposed: str | None, expected: str | None = None) -> None:
    approved = approval.APPROVED_REQUEST51_SHA256
    if approved is None or approved != proposed or (expected is not None and approved != expected):
        raise CollectionBlocked("Owner approval for the exact request 51 proposal is pending.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "check", "resume", "verify"))
    parser.add_argument("--approved-sha256")
    args = parser.parse_args()
    try:
        if args.mode == "resume":
            _require_approval(args.approved_sha256)
            if TARGET.exists():
                raise PackError("The request 51 continuation already has a local journal.")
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
            raise PackError("The saved request 51 proposal differs from exact replay.")
        if args.mode in ("prepare", "check"):
            print(
                f"Offline request 51 · {recovered.state.logical} applied actions · proposal {sha}"
            )
            return 0
        if args.mode == "resume":
            _require_approval(args.approved_sha256, sha)
            client = LiveClient(os.environ.get("OPENROUTER_API_KEY", ""))
            _collect(plan, cases, recovered, client)
            recovered = prepare(plan, cases)
        report = verify_segment(plan, cases, recovered)
        path = TARGET / "summary.json"
        if args.mode == "resume":
            with path.open("xb") as out:
                out.write(encode(report))
        elif path.is_file() and _read(path) != encode(report):
            raise PackError("The request 51 summary differs from independent replay.")
        print(f"Request 51 segment {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 51 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
