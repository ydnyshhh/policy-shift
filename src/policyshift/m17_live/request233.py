"""Continue the verified Phase A prefix on a dedicated inference key."""

import argparse
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import JOURNAL, Money, Receipt, _db, _meta
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import approval, dedicated, request56, request215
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
    MAX_REQUESTS,
    Billing,
    LiveClient,
    Preflight,
    RouteEvidence,
    Source,
    expected_route,
    verify_preflight,
)
from policyshift.m17_live.request51 import Link
from policyshift.m17_live.request56 import normalized_billing
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study_live.settlement import Generation

TARGET = ROOT / "phase-a-from-request-233"
PACKET = ROOT / "phase-a-request-233-proposal-v2"
AUDIT = ROOT / "phase-a-request-215-post-stop-billing.json"
AUDIT_SHA = "05d2196690bb3da246209e476687b0f1796f3c1faefa941f3b7eb6d96d6e8129"
PARENT_JOURNAL = "ab9bbda0e39d4173086b524b6b3fc79e61fb80d8654adaa8e3da686436da0aa6"
PARENT_SUMMARY = "3f08c69bbdf11b910ca287d8ede51331de5ed21664596294594a63319393e018"
STOP = 232
KEY_ENV = "OPENROUTER_M17_API_KEY"


class Proposal(Contract):
    schema_version: str = "m17-request-233-dedicated-2"
    review_status: str = "review_pending"
    source: Source
    launcher_sha256: Digest
    dedicated_gate_sha256: Digest
    plan_sha256: Digest
    parent_summary_sha256: Digest = PARENT_SUMMARY
    parent_journal_sha256: Digest = PARENT_JOURNAL
    receipt_audit_sha256: Digest = AUDIT_SHA
    run_id: Digest
    route: RouteEvidence
    anchor: Receipt
    preserved_actions: int
    next_physical: int
    next_logical: int
    assignment_id: Digest
    through_assignment: int = 24
    maximum_physical_requests: int = MAX_REQUESTS
    request_sha256: Digest
    request_bytes: int
    cumulative_cap_usd: Money = CAP
    settled_usd: Money
    remaining_usd: Money
    reserve_usd: Money


@dataclass
class Recovery:
    proposal: Proposal
    state: ReplayState


def _recover(plan: Plan, cases: dict[str, Case], run: Launch, state: ReplayState) -> Recovery:
    last = state.last
    if (
        not state.closed
        or (state.physical, state.dispatches, state.logical, len(state.seen)) != (STOP,) * 4
        or state.held != 0
        or not 0 < state.settled < CAP
        or state.position >= 24
        or last is None
        or last.physical != STOP
        or last.failure != request215.STOP_REASON
        or last.settlement is None
        or last.settlement.cancelled
        or last.step_sha256 is None
    ):
        raise PackError("Request 233 requires the intact, settled 232-action prefix.")
    row = plan.ordered[state.position]
    worker = _worker(state, cases, run, row)
    body = worker.request(plan)
    state.closed = False
    state.last = None
    state.reconciled = state.settled
    return Recovery(
        Proposal(
            source=run.source,
            launcher_sha256=digest(_read(Path(__file__))),
            dedicated_gate_sha256=digest(_read(Path(dedicated.__file__))),
            plan_sha256=plan.sha256,
            run_id=run.run_id,
            route=expected_route(plan),
            anchor=last.settlement,
            preserved_actions=state.logical,
            next_physical=state.physical + 1,
            next_logical=len(worker.steps) + 1,
            assignment_id=row.assignment_id,
            request_sha256=digest(body),
            request_bytes=len(body),
            settled_usd=state.settled,
            remaining_usd=CAP - state.settled,
            reserve_usd=plan.historical_request_reserve_usd,
        ),
        state,
    )


def prepare(plan: Plan, cases: dict[str, Case]) -> Recovery:
    parent = request215.prepare(plan, cases)
    report = request215.verify_segment(plan, cases, parent)
    sha, meta, _ = _read_segment(request215.TARGET)
    summary = _read(request215.TARGET / "summary.json")
    audit_raw = _read(AUDIT)
    if (
        sha != PARENT_JOURNAL
        or report.journal_sha256 != sha
        or digest(summary) != PARENT_SUMMARY
        or summary != encode(report)
        or digest(audit_raw) != AUDIT_SHA
        or report.ending.reason != request215.STOP_REASON
        or report.source != "openrouter_model_episode"
    ):
        raise PackError("Request 232 artifacts differ from the verified stop.")
    audit = json.loads(audit_raw)
    recent = {
        entry.physical: entry.settlement.generation
        for trace in report.trace
        for entry in trace.entries
        if entry.physical > request215.STOP and entry.settlement is not None
    }
    independent = audit["independent_receipts"]
    if (
        (audit["journal_sha256"], audit["summary_sha256"]) != (sha, PARENT_SUMMARY)
        or set(recent) != set(range(request215.STOP + 1, STOP + 1))
        or len(independent) != len(recent)
        or {
            item["physical"]: Generation.model_validate_json(json.dumps(item["receipt"]))
            for item in independent
        }
        != recent
    ):
        raise PackError("Independent receipts do not match all 18 actions in the prior segment.")
    return _recover(plan, cases, Launch.model_validate_json(meta["launch"]), parent.state)


def _binding(
    plan: Plan, proposal: Proposal, evidence: Preflight, wire: list[Billing]
) -> tuple[Launch, Link]:
    verify_preflight(plan, evidence, prior=proposal.settled_usd)
    if (
        evidence.route != proposal.route
        or evidence.source != proposal.source
        or evidence.after.key_usage_usd != 0
        or evidence.after.key_byok_usage_usd != 0
        or len(wire) != 3
        or any(item.key_remaining_usd < proposal.remaining_usd for item in wire)
        or [normalized_billing(item) for item in wire] != [evidence.after] * 3
    ):
        raise CollectionBlocked("The dedicated-key launch evidence differs from the proposal.")
    return Launch(
        source=evidence.source,
        preflight=evidence,
        preflight_sha256=digest(encode(evidence)),
        run_id=proposal.run_id,
    ), Link(
        proposal_sha256=digest(encode(proposal)),
        parent_journal_sha256=proposal.parent_journal_sha256,
        next_request_sha256=proposal.request_sha256,
        fresh_receipt=proposal.anchor,
    )


def _require_approval(sha: str | None) -> None:
    if sha is None or sha != approval.APPROVED_REQUEST233_SHA256:
        raise CollectionBlocked("Owner approval for the bound request 233 proposal is pending.")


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
    wire: list[Billing] = []
    transport, evidence = dedicated.qualify(
        plan,
        inference,
        history,
        prior=proposal.settled_usd,
        reconciled=history.billing(),
        anchor=proposal.anchor,
        record=wire.append,
    )
    run, link = _binding(plan, proposal, evidence, wire)
    if not 0 <= (datetime.now(UTC) - evidence.checked_at).total_seconds() <= 120:
        raise CollectionBlocked("The dedicated-key preflight expired.")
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
        raise PackError("The request 233 journal has no qualified link.")
    run = Launch.model_validate_json(meta["launch"])
    link = Link.model_validate_json(meta["link"])
    end = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    with _db(TARGET, readonly=True) as db:
        raw = db.execute("SELECT seq, body FROM billing_wire ORDER BY seq").fetchall()
    wire = [Billing.model_validate_json(body) for _, body in raw]
    if (
        digest(_read(TARGET / JOURNAL)) != sha
        or raw != [(i, encode(sample)) for i, sample in enumerate(wire, 1)]
        or encode(run) != meta["launch"]
        or encode(link) != meta["link"]
        or (end is not None and encode(end) != meta["end"])
        or (run, link) != _binding(plan, recovered.proposal, run.preflight, wire[:3])
    ):
        raise PackError("The request 233 journal differs from its verified link.")
    request56._verify_wire(wire[3:], [Turn.model_validate_json(body) for _, body in rows], end)
    _scan(plan, cases, run, rows, recovered.state, first_request_sha256=link.next_request_sha256)
    return _report(plan, run, sha, recovered.state, end, prior=recovered.proposal.settled_usd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "check", "resume", "verify"))
    args = parser.parse_args()
    try:
        if args.mode == "resume" and TARGET.exists():
            raise PackError("The request 233 continuation already has a local journal.")
        plan, cases = load_inputs(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m12-v2/qa-final"),
            Path("configs/experiments/m17-wafer-historical.json"),
        )
        verify_plan(plan, ROOT / "plan")
        recovered = prepare(plan, cases)
        proposal = encode(recovered.proposal)
        sha = digest(proposal)
        files = {"proposal.json": proposal, "SHA256SUMS": f"{sha}  proposal.json\n".encode()}
        if args.mode == "prepare" and not PACKET.exists():
            _write_tree(PACKET, files)
        _inventory(PACKET, set(files))
        if any(_read(PACKET / name) != raw for name, raw in files.items()):
            raise PackError("The saved request 233 proposal differs from independent replay.")
        if args.mode in ("prepare", "check"):
            print(f"Offline request 233 · {recovered.state.logical} actions · proposal {sha}")
            return 0
        if args.mode == "resume":
            _require_approval(sha)
            key = os.environ.get(KEY_ENV)
            if not key:
                raise CollectionBlocked(f"The unused, dedicated {KEY_ENV} is missing.")
            _collect(
                plan,
                cases,
                recovered,
                LiveClient(key),
                LiveClient(os.environ.get("OPENROUTER_API_KEY", "")),
            )
            recovered = prepare(plan, cases)
        report = verify_segment(plan, cases, recovered)
        path = TARGET / "summary.json"
        if args.mode == "resume":
            with path.open("xb") as out:
                out.write(encode(report))
        elif path.is_file() and _read(path) != encode(report):
            raise PackError("The request 233 summary differs from independent replay.")
        terminal = sum(row.terminal is not None for row in report.trace)
        print(f"Request 233 segment · {report.ending.reason} · {terminal}/24 terminal")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 233 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
