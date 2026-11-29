"""Prepare, qualify and independently verify the linked Phase A continuation."""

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

from pydantic import AwareDatetime

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import Money, Receipt, _db, _meta, _with_receipt
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import approval
from policyshift.m17_live.collection import (
    Clock,
    Ending,
    Launch,
    Pause,
    ReplayState,
    Report,
    Transport,
    Turn,
    _drive,
    _fits,
    _initial_replay,
    _read_segment,
    _report,
    _scan,
    _settlement,
)
from policyshift.m17_live.preflight import (
    CAP,
    MAX_REQUESTS,
    TARGET,
    Billing,
    LiveClient,
    LookupEvent,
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
from policyshift.study_live.settlement import Generation

ROOT = Path("artifacts/m17")
PROPOSAL_ROOT = ROOT / "phase-a-request-10-proposal"
LINK_ROOT = ROOT / "phase-a-from-request-10"
STOPPED_REQUEST = 9
JOURNAL_SHA = "49e591e7047a59064aca1e72f199216e73ae562c5f48cec8dab91e855128c373"
SUMMARY_SHA = "07b840d1490d531bd87b9b8db33a349e39860ef81d71812cdb469508f0557c4e"
RECEIPT_SHA = "948da93bf3e3115f0a37df22ec6da08ab170142d910e80508734cc20c38c5859"
COUNTER_SHA = "e7336fb89c9e7a688aee9b6417d9794bcb35ced386867114da9527a4acbc4274"
RECOVERY_SHA = "4de9a56c50e3787c3bd4804afc40d8736bc4b89c4615a6bfa62588c01e22eeb6"


class BillingSample(Contract):
    at_utc: AwareDatetime
    billing: Billing


class Proof(Contract):
    journal_sha256: Digest
    summary_sha256: Digest
    receipt_audit_sha256: Digest
    counter_audit_sha256: Digest
    receipt: Generation
    counters: tuple[BillingSample, BillingSample]


class Proposal(Contract):
    schema_version: Literal["m17-phase-a-link-proposal-1"] = "m17-phase-a-link-proposal-1"
    approval_status: Literal["approval_pending"] = "approval_pending"
    review_status: Literal["review_pending"] = "review_pending"
    source: Source
    launcher_sha256: Digest
    plan_sha256: Digest
    settings_sha256: Digest
    route: RouteEvidence
    route_sha256: Digest
    parent_journal_sha256: Digest
    parent_summary_sha256: Digest
    proof_sha256: Digest
    original_run_id: Digest
    active_assignment_id: Digest
    late_receipt_sha256: Digest
    late_step_sha256: Digest
    settled_actions: int
    next_physical: int
    next_logical: int
    next_request_sha256: Digest
    next_request_bytes: int
    maximum_additional_requests: int
    prior_spend_usd: Money
    cumulative_cap_usd: Money
    maximum_additional_spend_usd: Money
    per_request_reserve_usd: Money


class Link(Contract):
    schema_version: Literal["m17-phase-a-link-1"] = "m17-phase-a-link-1"
    proposal_sha256: Digest
    parent_journal_sha256: Digest
    parent_summary_sha256: Digest
    proof_sha256: Digest
    prior_spend_usd: Money
    first_request_sha256: Digest
    next_physical: int
    fresh_receipt: Generation
    fresh_billing: Billing


@dataclass
class Recovery:
    parent: Path
    initial: Launch
    proof: Proof
    proposal: Proposal
    state: ReplayState


def _launcher_digest() -> str:
    base = Path(__file__).resolve().parent
    return digest(
        b"".join(
            name.encode() + b"\0" + bytes.fromhex(digest(_read(base / name)))
            for name in ("collection.py", "continuation.py", "preflight.py")
        )
    )


def recover(plan: Plan, cases: dict[str, Case], parent: Path, proof: Proof) -> Recovery:
    original, initial, state = _initial_replay(plan, cases, parent)
    raw_summary = _read(parent / "summary.json")
    last = state.last
    prior = state.settled + proof.receipt.meter.cost_usd
    first_sample, second_sample = proof.counters
    if (
        original.journal_sha256 != proof.journal_sha256
        or raw_summary != encode(original)
        or digest(raw_summary) != proof.summary_sha256
        or original.ending.reason != "generation_settlement_unavailable"
        or state.physical != STOPPED_REQUEST
        or state.dispatches != STOPPED_REQUEST
        or state.position != 0
        or state.logical != STOPPED_REQUEST - 1
        or state.reconciled != state.settled
        or state.held != plan.historical_request_reserve_usd
        or last is None
        or last.response is None
        or last.settlement is not None
        or len(state.seen) != STOPPED_REQUEST - 1
        or not 0 <= prior < CAP
        or first_sample.billing != second_sample.billing
        or (second_sample.at_utc - first_sample.at_utc).total_seconds() < 4
        or not matched_billing(initial.preflight.after, second_sample.billing, prior)
    ):
        raise PackError(
            "The exact stopped prefix and the independently balanced late receipt are required."
        )
    current = state.drivers[last.assignment_id]
    _settlement(plan, last.response, proof.receipt, state.seen)
    applied = _with_receipt(current, last, Receipt(generation=proof.receipt))
    if not isinstance(applied, Turn) or applied.step_sha256 is None or current.frame.terminal:
        raise PackError(
            "The late response must restore one action to the unfinished first assignment."
        )
    state.grouped[last.assignment_id][-1] = applied
    state.seen.add(proof.receipt.meter.generation)
    state.settled = state.reconciled = prior
    state.held = Decimal(0)
    state.logical += 1
    state.closed = False
    state.last = None
    body = current.request(plan)
    route = expected_route(plan)
    proposal = Proposal(
        source=original.source,
        launcher_sha256=_launcher_digest(),
        plan_sha256=plan.sha256,
        settings_sha256=plan.settings_sha256,
        route=route,
        route_sha256=digest(encode(route)),
        parent_journal_sha256=original.journal_sha256,
        parent_summary_sha256=proof.summary_sha256,
        proof_sha256=digest(encode(proof)),
        original_run_id=initial.run_id,
        active_assignment_id=last.assignment_id,
        late_receipt_sha256=digest(encode(proof.receipt)),
        late_step_sha256=applied.step_sha256,
        settled_actions=state.logical,
        next_physical=state.physical + 1,
        next_logical=len(current.steps) + 1,
        next_request_sha256=digest(body),
        next_request_bytes=len(body),
        maximum_additional_requests=MAX_REQUESTS - state.physical,
        prior_spend_usd=prior,
        cumulative_cap_usd=CAP,
        maximum_additional_spend_usd=CAP - prior,
        per_request_reserve_usd=plan.historical_request_reserve_usd,
    )
    return Recovery(parent, initial, proof, proposal, state)


def _proof() -> tuple[Proof, dict[str, object]]:
    files = (
        (TARGET / "journal.sqlite3", JOURNAL_SHA),
        (TARGET / "summary.json", SUMMARY_SHA),
        (ROOT / "phase-a-late-receipt-audit.json", RECEIPT_SHA),
        (ROOT / "phase-a-counter-recheck.json", COUNTER_SHA),
        (ROOT / "phase-a-recovery-replay.json", RECOVERY_SHA),
    )
    raw = [_read(path) for path, _ in files]
    if any(digest(data) != expected for data, (_, expected) in zip(raw, files, strict=True)):
        raise PackError("A preserved M17.1 source no longer matches its pinned evidence hash.")
    receipt, counter, audited_replay = (json.loads(data) for data in raw[2:])
    if (
        not receipt["receipt_matches_retained_response"]
        or receipt["request"] != STOPPED_REQUEST
        or (receipt["journal_sha256"], receipt["summary_sha256"]) != (JOURNAL_SHA, SUMMARY_SHA)
        or not counter["account_reconciled"]
        or counter["receipt_audit_sha256"] != RECEIPT_SHA
        or receipt["additional_dispatches"] != 0
        or counter["additional_dispatches"] != 0
    ):
        raise PackError("Late settlement evidence has the wrong binding or disposition.")
    last_event = LookupEvent.model_validate_json(json.dumps(receipt["lookup_events"][-1]))
    if last_event.receipt is None:
        raise PackError("The read-only audit contains no late generation receipt.")
    one, two = (
        BillingSample.model_validate_json(json.dumps(row)) for row in counter["samples"][-2:]
    )
    return Proof(
        journal_sha256=JOURNAL_SHA,
        summary_sha256=SUMMARY_SHA,
        receipt_audit_sha256=RECEIPT_SHA,
        counter_audit_sha256=COUNTER_SHA,
        receipt=last_event.receipt,
        counters=(one, two),
    ), audited_replay


def prepare(plan: Plan, cases: dict[str, Case]) -> Recovery:
    proof, audit = _proof()
    recovered = recover(plan, cases, TARGET, proof)
    item = recovered.proposal
    if (
        item.source != "openrouter_model_episode"
        or item.next_request_sha256 != audit["next_request_sha256"]
        or item.next_physical != audit["next_physical_if_separately_approved"]
        or item.late_step_sha256 != audit["late_step_sha256"]
        or item.settled_actions != audit["verified_logical_actions_in_memory"]
        or str(item.prior_spend_usd) != audit["settled_total_usd"]
    ):
        raise PackError("Independent recovery differs from the retained read-only replay.")
    return recovered


def _documents(recovery: Recovery) -> dict[str, bytes]:
    docs = {"proposal.json": encode(recovery.proposal), "proof.json": encode(recovery.proof)}
    docs["SHA256SUMS"] = "".join(
        f"{digest(raw)}  {name}\n" for name, raw in sorted(docs.items())
    ).encode()
    return docs


def _verify_documents(root: Path, recovery: Recovery) -> None:
    docs = _documents(recovery)
    _inventory(root, set(docs))
    if any(_read(root / name) != raw for name, raw in docs.items()):
        raise PackError("The saved continuation proposal or its proof differs from exact replay.")


def require_approval(proposal: Proposal) -> str:
    sha = digest(encode(proposal))
    if approval.APPROVED_PROPOSAL_SHA256 != sha:
        raise CollectionBlocked("M17.1 request 10 production continuation approval is pending")
    return sha


def _checked(
    plan: Plan, recovery: Recovery, evidence: Preflight, receipt: Generation, billing: Billing
) -> tuple[Launch, Link]:
    item = recovery.proposal
    verify_preflight(plan, evidence, prior=item.prior_spend_usd)
    if (
        evidence.source != item.source
        or evidence.route_sha256 != item.route_sha256
        or receipt != recovery.proof.receipt
        or billing != evidence.after
        or not matched_billing(recovery.initial.preflight.after, billing, item.prior_spend_usd)
        or not _fits(plan, billing, item.prior_spend_usd, item.prior_spend_usd)
    ):
        raise CollectionBlocked(
            "fresh route, receipt or cumulative billing does not match the link"
        )
    run = Launch(
        source=item.source,
        preflight=evidence,
        preflight_sha256=digest(encode(evidence)),
        run_id=item.original_run_id,
    )
    link = Link(
        proposal_sha256=digest(encode(item)),
        parent_journal_sha256=item.parent_journal_sha256,
        parent_summary_sha256=item.parent_summary_sha256,
        proof_sha256=item.proof_sha256,
        prior_spend_usd=item.prior_spend_usd,
        first_request_sha256=item.next_request_sha256,
        next_physical=item.next_physical,
        fresh_receipt=receipt,
        fresh_billing=billing,
    )
    return run, link


def fresh_checks(plan: Plan, recovery: Recovery, client: LiveClient) -> tuple[Launch, Link]:
    if recovery.proposal.source == "openrouter_model_episode":
        require_approval(recovery.proposal)
    evidence = preflight(plan, client, prior=recovery.proposal.prior_spend_usd)
    events = client.lookups(recovery.proof.receipt.meter.generation)
    receipt = events[-1].receipt if events else None
    if receipt is None:
        raise CollectionBlocked("the late receipt is unavailable in fresh read-only preflight")
    return _checked(plan, recovery, evidence, receipt, client.billing())


def collect_linked(
    plan: Plan,
    cases: dict[str, Case],
    recovery: Recovery,
    run: Launch,
    link: Link,
    output: Path,
    client: Transport,
    *,
    clock: Clock = monotonic,
    pause: Pause = sleep,
    progress: Callable[[str], None] | None = None,
) -> None:
    if recovery.proposal.source == "openrouter_model_episode":
        require_approval(recovery.proposal)
    if output.resolve().is_relative_to(recovery.parent.resolve()):
        raise PackError("The linked run needs a fresh directory outside the preserved parent.")
    fresh = recover(plan, cases, recovery.parent, recovery.proof)
    if fresh.proposal != recovery.proposal or (run, link) != _checked(
        plan, fresh, run.preflight, link.fresh_receipt, link.fresh_billing
    ):
        raise PackError("The launch does not bind the exact original prefix and fresh preflight.")
    if client.source != run.source:
        raise PackError("The continuation transport and run source differ.")
    if run.source == "openrouter_model_episode" and not (
        0 <= (datetime.now(UTC) - run.preflight.checked_at).total_seconds() <= 120
    ):
        raise CollectionBlocked("the continuation preflight has expired")
    if client.billing() != link.fresh_billing:
        raise CollectionBlocked("billing changed between linked preflight and launch")
    with _db(output, fresh=True) as db:
        _meta(db, run, "launch")
        _meta(db, link, "link")
        ending = _drive(
            db,
            plan,
            cases,
            client,
            run,
            fresh.state,
            clock,
            pause,
            progress,
            first_request_sha256=link.first_request_sha256,
        )
        _meta(db, ending, "end")


def verify_link(plan: Plan, cases: dict[str, Case], recovery: Recovery, root: Path) -> Report:
    fresh = recover(plan, cases, recovery.parent, recovery.proof)
    journal_sha, metadata, rows = _read_segment(root)
    if fresh.proposal != recovery.proposal or not (
        {"launch", "link"} <= metadata.keys() <= {"launch", "link", "end"}
    ):
        raise PackError("The linked segment lacks its exact parent binding.")
    run = Launch.model_validate_json(metadata["launch"])
    link = Link.model_validate_json(metadata["link"])
    end = Ending.model_validate_json(metadata["end"]) if "end" in metadata else None
    if (
        encode(run) != metadata["launch"]
        or encode(link) != metadata["link"]
        or (end is not None and encode(end) != metadata["end"])
        or (run, link)
        != _checked(plan, fresh, run.preflight, link.fresh_receipt, link.fresh_billing)
    ):
        raise PackError("The saved link fails independent parent or route verification.")
    _scan(plan, cases, run, rows, fresh.state, first_request_sha256=link.first_request_sha256)
    return _report(plan, run, journal_sha, fresh.state, end, prior=link.prior_spend_usd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=("prepare", "verify-proposal", "preflight", "resume", "verify")
    )
    parser.add_argument("--proposal", type=Path, default=PROPOSAL_ROOT)
    args = parser.parse_args()
    try:
        if args.mode in ("preflight", "resume") and approval.APPROVED_PROPOSAL_SHA256 is None:
            raise CollectionBlocked("M17.1 request 10 production continuation approval is pending")
        plan, cases = load_inputs(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m12-v2/qa-final"),
            Path("configs/experiments/m17-wafer-historical.json"),
        )
        verify_plan(plan, ROOT / "plan")
        recovery = prepare(plan, cases)
        proposal = recovery.proposal
        if args.mode == "prepare":
            if args.proposal.resolve().is_relative_to(TARGET.resolve()):
                raise PackError("Save the proposal outside the preserved parent.")
            _write_tree(args.proposal, _documents(recovery))
        else:
            _verify_documents(args.proposal, recovery)
        if args.mode in ("prepare", "verify-proposal"):
            print(
                f"Offline request {proposal.next_physical} · {proposal.settled_actions} actions "
                f"replayed · USD {proposal.prior_spend_usd} settled · "
                f"proposal {digest(encode(proposal))}",
                flush=True,
            )
            return 0
        if args.mode in ("preflight", "resume"):
            require_approval(proposal)
            if args.mode == "resume" and LINK_ROOT.exists():
                raise PackError("The approved continuation already has a local segment.")
            client = LiveClient(os.environ.get("OPENROUTER_API_KEY", ""))
            run, link = fresh_checks(plan, recovery, client)
            print(f"Linked read-only preflight passed for request {link.next_physical}", flush=True)
            if args.mode == "preflight":
                return 0
            collect_linked(plan, cases, recovery, run, link, LINK_ROOT, client, progress=print)
        report = verify_link(plan, cases, recovery, LINK_ROOT)
        if args.mode == "resume":
            with (LINK_ROOT / "summary.json").open("xb") as out:
                out.write(encode(report))
        elif (LINK_ROOT / "summary.json").exists() and (
            _read(LINK_ROOT / "summary.json") != encode(report)
        ):
            raise PackError("The linked summary differs from independent replay.")
        print(f"Linked disposition {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (PackError, OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"M17.1 continuation blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
