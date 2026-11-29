"""Prepare a linked continuation that preserves actions before a cancelled request."""

import json
import sqlite3
from argparse import ArgumentParser
from collections.abc import Iterator
from contextlib import closing, contextmanager
from decimal import Decimal
from os import getenv
from pathlib import Path
from time import sleep
from typing import Literal
from urllib.parse import urlencode

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _json_line, _read, _reject_alias, _write_tree
from policyshift.procedural.spec import digest
from policyshift.research.followup import Cell, Followup, build
from policyshift.research.followup import verify as verify_plan
from policyshift.research.followup_live import (
    JOURNAL,
    LIVE,
    ROOT,
    CancellationLink,
    FollowupClient,
    Report,
    Segment,
    _body,
    _drive,
    _fits,
    _prefix_sha256,
    _read_cancellation,
    _restore_actions,
    _scope,
    _validate_meter,
    preflight,
    verify,
)
from policyshift.research.followup_resume import RESUMED, _launch, recovered
from policyshift.research.followup_resume import verify_link as verify_previous_link
from policyshift.runner.environment import Environment, Task
from policyshift.runner.plan import read_json
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD
from policyshift.study.plan import load
from policyshift.study_live.collection import _encode
from policyshift.study_live.recovery import Money
from policyshift.study_live.settlement import CAP, Generation, generation_from, validate_settlement

# The owner's explicit approval binds this exact prepared proposal digest.
APPROVED: str | None = "55e63fa65dbf6b223817e8a8ab086c94e88d08fb6c35efc5c580826c14fb2dfa"
TARGET = ROOT / "followup-after-cancellation"
PROPOSAL = ROOT / "followup-request-131-proposal"
STOPPED_REQUEST = 130
SETTLED_ACTIONS = 26


class Proposal(Contract):
    schema_version: Literal["m14.2-cancellation-continuation-v1"] = (
        "m14.2-cancellation-continuation-v1"
    )
    approval_status: Literal["pending"] = "pending"
    review_status: Literal["review_pending"] = "review_pending"
    paid_requests_sent: Literal[0] = 0
    transport_replacement: Literal["one_explicitly_approved_replacement"] = (
        "one_explicitly_approved_replacement"
    )
    frozen_plan_sha256: Digest
    stopped_journal_sha256: Digest
    stopped_summary_sha256: Digest
    preserved_run_id: str
    stopped_prefix_sha256: Digest
    receipt_sha256: Digest
    attribution_sha256: Digest
    intervening_audit_sha256: Digest
    cancelled_request: int
    cancelled_receipt: Generation
    settled_actions_replayed: int
    next_request: int
    next_policy_action: int
    active_cell: Cell
    first_request_sha256: Digest
    first_request_bytes: int
    remaining: tuple[Cell, ...]
    maximum_additional_requests: int
    prior_completed_receipt_spend_usd: Money
    prior_budgeted_spend_usd: Money
    cumulative_cap_usd: Money
    maximum_additional_spend_usd: Money
    per_request_reservation_usd: Money
    audited_key_usage_usd: Money
    audited_byok_usage_usd: Money


def _proposal(
    plan: Followup,
    tasks: dict[str, Task],
    conn: sqlite3.Connection,
    report: Report,
    journal_sha: str,
    summary_sha: str,
    receipt_raw: bytes,
    attribution_raw: bytes,
    intervening_raw: bytes,
) -> Proposal:
    receipt = json.loads(receipt_raw)
    attribution = json.loads(attribution_raw)
    intervening = json.loads(intervening_raw)
    remaining = plan.assignments[6:]
    first = remaining[0]
    row = conn.execute(
        "SELECT assignment,request_sha256,request_bytes,reserved_usd,response,settlement "
        "FROM turn WHERE seq=?",
        (STOPPED_REQUEST,),
    ).fetchone()
    if (
        report.ending.reason != "provider_timeout"
        or report.ending.assignment_id != first.assignment.id
        or report.usage.reserved != STOPPED_REQUEST
        or report.usage.settled != STOPPED_REQUEST - 1
        or report.held_usd != REQUEST_RESERVE_USD
        or tuple(r.status for r in report.results)
        != ("score_valid",) * 6 + ("unfinished",) + ("not_run",) * 5
        or row
        != (
            first.assignment.id,
            receipt["request_sha256"],
            receipt["request_bytes"],
            str(REQUEST_RESERVE_USD),
            None,
            None,
        )
        or receipt["request"] != STOPPED_REQUEST
        or receipt["cancelled"] is not True
        or receipt["retained_policy_response"] is not False
        or receipt["candidate_cost_matches_key_increase"] is not True
    ):
        raise PackError("The stopped run does not bound the approved cancellation recovery.")
    if (
        any(e["linked_journal_sha256"] != journal_sha for e in (attribution, intervening))
        or receipt["journal_sha256"] != journal_sha
        or attribution["linked_summary_sha256"] != summary_sha
        or attribution["request_130_candidate_evidence_sha256"] != digest(receipt_raw)
        or intervening["previous_reconciliation_sha256"] != digest(attribution_raw)
        or intervening["lookup_errors"]
        or any(e["paid_requests_sent"] for e in (receipt, attribution, intervening))
        or Decimal(intervening["residual_across_combined_windows_usd"])
        or Decimal(intervening["intervening_excess_at_preflight_usd"])
        != Decimal(attribution["unreconciled_usd"])
    ):
        raise PackError("The cancellation receipt and accounting artifacts are inconsistent.")
    cancelled = Generation.model_validate_json(_json_line(receipt["generation"]))
    validate_settlement(cancelled.meter, cancelled)
    seen = {
        Generation.model_validate_json(raw).meter.generation
        for (raw,) in conn.execute("SELECT settlement FROM turn WHERE settlement IS NOT NULL")
    }
    _validate_meter(cancelled.meter, seen)
    original_segment = Segment.model_validate_json(
        conn.execute("SELECT body FROM continuation").fetchone()[0]
    )
    continued = report.usage.cost_usd - original_segment.prior_spend_usd
    attributed_spend = report.usage.cost_usd + cancelled.meter.cost_usd
    key_delta = Decimal(attribution["key_delta_usd"])
    if (
        continued != Decimal(attribution["verified_segment_receipts_usd"])
        or cancelled.meter.cost_usd != Decimal(attribution["request_130_candidate_charge_usd"])
        or attributed_spend != Decimal(attribution["cumulative_spend_if_candidate_attributed_usd"])
        or key_delta
        != continued
        + cancelled.meter.cost_usd
        + Decimal(attribution["outside_journal_spend_usd"])
        + Decimal(intervening["intervening_excess_at_preflight_usd"])
        or attributed_spend + REQUEST_RESERVE_USD > CAP
    ):
        raise PackError("The recovered charges do not reconcile within the cumulative cap.")
    env = Environment(tasks[first.assignment.task_id], report.run_id)
    history, _ = _restore_actions(conn, first.assignment.id, env)
    if env.frame.terminal or len(history) != SETTLED_ACTIONS:
        raise PackError("The interrupted assignment did not recover all settled policy actions.")
    body = _body(plan, first, env, history)
    if (digest(body), len(body)) != (receipt["request_sha256"], receipt["request_bytes"]):
        raise PackError("The reinstated logical action does not match the cancelled request bytes.")
    return Proposal(
        frozen_plan_sha256=plan.sha256,
        stopped_journal_sha256=journal_sha,
        stopped_summary_sha256=summary_sha,
        preserved_run_id=report.run_id,
        stopped_prefix_sha256=_prefix_sha256(conn, STOPPED_REQUEST),
        receipt_sha256=digest(receipt_raw),
        attribution_sha256=digest(attribution_raw),
        intervening_audit_sha256=digest(intervening_raw),
        cancelled_request=STOPPED_REQUEST,
        cancelled_receipt=cancelled,
        settled_actions_replayed=len(history),
        next_request=STOPPED_REQUEST + 1,
        next_policy_action=len(history) + 1,
        active_cell=first,
        first_request_sha256=digest(body),
        first_request_bytes=len(body),
        remaining=remaining,
        maximum_additional_requests=min(
            plan.max_requests - STOPPED_REQUEST,
            sum(c.assignment.action_cap for c in remaining) - len(history),
        ),
        prior_completed_receipt_spend_usd=report.usage.cost_usd,
        prior_budgeted_spend_usd=attributed_spend,
        cumulative_cap_usd=CAP,
        maximum_additional_spend_usd=CAP - attributed_spend,
        per_request_reservation_usd=REQUEST_RESERVE_USD,
        audited_key_usage_usd=original_segment.preflight.key_usage_usd + key_delta,
        audited_byok_usage_usd=original_segment.preflight.key_byok_usage_usd,
    )


def link_preflight(
    client: FollowupClient, p: Proposal, stopped: sqlite3.Connection
) -> CancellationLink:
    approved = _json_line(p.model_dump(mode="json"))
    if APPROVED is None or digest(approved) != APPROVED:
        raise CollectionBlocked("cancellation_continuation_approval_pending")
    controls = tuple(
        Generation.model_validate_json(raw)
        for (raw,) in stopped.execute(
            "SELECT settlement FROM turn WHERE settlement IS NOT NULL ORDER BY seq DESC LIMIT 2"
        )
    )
    baseline = preflight(client, (*controls, p.cancelled_receipt))
    cancelled = client._request(
        "/generation?" + urlencode({"id": p.cancelled_receipt.meter.generation})
    )
    data = cancelled.get("data")
    if (
        not isinstance(data, dict)
        or data.get("cancelled") is not True
        or generation_from(cancelled) != p.cancelled_receipt
    ):
        raise CollectionBlocked("cancelled_generation_status_or_cost_changed")
    if (
        baseline.key_usage_usd < p.audited_key_usage_usd
        or baseline.key_byok_usage_usd != p.audited_byok_usage_usd
    ):
        raise CollectionBlocked("key_usage_regressed_or_byok_changed_since_billing_audit")
    sleep(10)
    if client.key_usage() != (
        baseline.key_usage_usd,
        baseline.key_byok_usage_usd,
        baseline.key_remaining_usd,
    ):
        raise CollectionBlocked("saved_key_usage_changed_during_preflight")
    segment = Segment(
        approval_sha256=APPROVED,
        original_journal_sha256=p.stopped_journal_sha256,
        prefix_sha256=p.stopped_prefix_sha256,
        prior_requests=p.cancelled_request,
        prior_spend_usd=p.prior_budgeted_spend_usd,
        first_assignment=p.active_cell.assignment.id,
        first_request_sha256=p.first_request_sha256,
        first_request_bytes=p.first_request_bytes,
        preflight=baseline,
    )
    if not _fits(segment.prior_spend_usd, _launch(stopped), segment):
        raise CollectionBlocked("budget_guard_stopped_before_dispatch")
    return CancellationLink(segment=segment, cancelled_receipt=p.cancelled_receipt)


def _bind(link: CancellationLink, proposal: Proposal) -> None:
    segment = link.segment
    if (
        APPROVED is None
        or digest(_json_line(proposal.model_dump(mode="json"))) != APPROVED
        or segment.approval_sha256 != APPROVED
        or segment.original_journal_sha256 != proposal.stopped_journal_sha256
        or segment.prefix_sha256 != proposal.stopped_prefix_sha256
        or segment.prior_requests != proposal.cancelled_request
        or segment.prior_spend_usd != proposal.prior_budgeted_spend_usd
        or segment.first_assignment != proposal.active_cell.assignment.id
        or segment.first_request_sha256 != proposal.first_request_sha256
        or segment.first_request_bytes != proposal.first_request_bytes
        or link.cancelled_receipt != proposal.cancelled_receipt
    ):
        raise CollectionBlocked("cancellation_continuation_outside_approval")


def collect_linked(
    plan: Followup,
    tasks: dict[str, Task],
    stopped: sqlite3.Connection,
    p: Proposal,
    link: CancellationLink,
    output: Path,
    client: FollowupClient,
) -> Report:
    _scope(plan)
    _bind(link, p)
    _reject_alias(output.parent)
    if _prefix_sha256(stopped, p.cancelled_request) != p.stopped_prefix_sha256:
        raise PackError("Stopped prefix changed after approval.")
    output.mkdir()
    with closing(sqlite3.connect(output / JOURNAL)) as conn:
        stopped.backup(conn)
        conn.execute("PRAGMA synchronous=FULL")
        with conn:
            conn.execute("CREATE TABLE cancellation_continuation (body TEXT NOT NULL)")
            conn.execute("INSERT INTO cancellation_continuation VALUES (?)", (_encode(link),))
            conn.execute("DELETE FROM ending")
        _drive(conn, plan, tasks, _launch(conn), client, link.segment, link.cancelled_receipt)
    result = verify(plan, tasks, output)
    with (output / "summary.json").open("xb") as stream:
        stream.write(_json_line(result.model_dump(mode="json")))
    return result


def verify_link(plan: Followup, tasks: dict[str, Task], p: Proposal, root: Path) -> Report:
    destination = root / JOURNAL
    _reject_alias(root)
    _reject_alias(destination)
    with closing(sqlite3.connect(destination.resolve().as_uri() + "?mode=ro", uri=True)) as linked:
        record = _read_cancellation(linked)
    if record is None:
        raise PackError("The cancellation continuation record is missing.")
    _bind(record, p)
    report = verify(plan, tasks, root)
    if _read(root / "summary.json") != _json_line(report.model_dump(mode="json")):
        raise PackError("Cancellation continuation summary does not match replay.")
    return report


@contextmanager
def recovery_inputs(
    plan: Followup, tasks: dict[str, Task]
) -> Iterator[tuple[Proposal, sqlite3.Connection]]:
    path = RESUMED / JOURNAL
    summary_path = RESUMED / "summary.json"
    _reject_alias(RESUMED)
    journal_sha, summary_sha = digest(_read(path)), digest(_read(summary_path))
    with recovered(
        plan,
        tasks,
        LIVE,
        ROOT / "followup-read-only-reconciliation.json",
        ROOT / "followup-billing-audit.json",
        ROOT / "followup-request-35-attributed/proposal.json",
    ) as (approval, previous):
        report = verify_previous_link(plan, tasks, approval, previous, RESUMED)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as stopped:
        stopped.execute("BEGIN")
        p = _proposal(
            plan,
            tasks,
            stopped,
            report,
            journal_sha,
            summary_sha,
            read_json(ROOT / "followup-request-130-generation.json"),
            read_json(ROOT / "followup-request-130-activity-export-10.json"),
            read_json(ROOT / "followup-request-130-intervening-audit.json"),
        )
        if digest(_read(path)) != journal_sha or digest(_read(summary_path)) != summary_sha:
            raise PackError("The stopped journal or summary changed during recovery.")
        yield p, stopped
    if digest(_read(path)) != journal_sha or digest(_read(summary_path)) != summary_sha:
        raise PackError("The stopped journal or summary changed.")


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "preflight", "collect", "verify"))
    parser.add_argument("--output", type=Path, default=PROPOSAL)
    args = parser.parse_args()
    try:
        if args.command in ("preflight", "collect") and APPROVED is None:
            raise CollectionBlocked("cancellation_continuation_approval_pending")
        if args.command == "collect" and TARGET.exists():
            raise CollectionBlocked("the_cancellation_continuation_directory_already_exists")
        parent, tasks = load(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m14/plan"),
            Path("artifacts/m12-v2/qa-final"),
        )
        plan = build(parent, tasks)
        verify_plan(plan, ROOT / "frozen-followup")
        with recovery_inputs(plan, tasks) as (p, stopped):
            raw = _json_line(p.model_dump(mode="json"))
            if args.command == "prepare":
                if any(
                    args.output.resolve().is_relative_to(root.resolve()) for root in (LIVE, RESUMED)
                ):
                    raise PackError("Use a new proposal directory outside the preserved journals.")
                _write_tree(
                    args.output,
                    {
                        "proposal.json": raw,
                        "SHA256SUMS": f"{digest(raw)}  proposal.json\n".encode(),
                    },
                )
                print(
                    f"Request {p.next_request} prepared with "
                    f"{p.settled_actions_replayed} retained actions."
                )
                return
            if args.command == "verify":
                report = verify_link(plan, tasks, p, TARGET)
            else:
                client = FollowupClient(getenv("OPENROUTER_API_KEY", ""))
                link = link_preflight(client, p, stopped)
                print(f"Verified key headroom USD {link.segment.preflight.key_remaining_usd}.")
                if args.command == "preflight":
                    return
                report = collect_linked(plan, tasks, stopped, p, link, TARGET, client)
        print(f"Settled USD {report.usage.cost_usd}; held USD {report.held_usd}.")
        if report.ending.reason or not report.account_reconciled:
            raise SystemExit(2)
    except (OSError, ValueError, sqlite3.Error, CollectionBlocked) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
