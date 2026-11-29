"""Prepare and launch the M14.2 continuation after the late request-161 receipt."""

import sqlite3
from argparse import ArgumentParser
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from os import getenv
from pathlib import Path
from time import sleep
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _json_line, _read, _reject_alias, _write_tree
from policyshift.procedural.spec import digest
from policyshift.research import followup_cancelled as cancelled
from policyshift.research.followup import Cell, Followup, build
from policyshift.research.followup import verify as verify_plan
from policyshift.research.followup_live import (
    JOURNAL,
    LIVE,
    ROOT,
    FollowupClient,
    Report,
    Segment,
    Source,
    _body,
    _drive,
    _fits,
    _prefix_sha256,
    _read_cancellation,
    _read_segment,
    _read_settlement_continuation,
    _restore_actions,
    _scope,
    _verify,
    preflight,
    verify,
)
from policyshift.research.followup_resume import RESUMED, _controls, _launch
from policyshift.runner.environment import Environment, Task
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import BASE_URL, REQUEST_RESERVE_USD
from policyshift.study.plan import load
from policyshift.study_live.collection import _encode
from policyshift.study_live.recovery import Money
from policyshift.study_live.settlement import (
    CAP,
    Completion,
    Generation,
    Meter,
    Preflight,
    validate_settlement,
)

# The owner's explicit approval binds this exact prepared proposal digest.
APPROVED: str | None = "26e2f556d70fe07e5fd3a814cacc02fc5694bffaa85f1fcaeba7f2acd6eb515f"
STOPPED_REQUEST = 161
SETTLED_ACTIONS = 22
RECEIPT = ROOT / "followup-request-161-read-only-20261129T054443389034Z.json"
PROPOSAL = ROOT / "followup-request-162-proposal"
TARGET = ROOT / "followup-after-late-settlement"


class ReceiptEvidence(Contract):
    source: Literal["openrouter_read_only_reconciliation", "synthetic_qa_fixture"]
    observed_utc: datetime
    request: int
    journal_sha256: Digest
    summary_sha256: Digest
    response_meter: Meter
    generation_status: Literal[200]
    generation_receipt: Generation
    key_usage_usd: Money
    key_byok_usage_usd: Money
    key_remaining_usd: Money
    segment_key_delta_usd: Money
    confirmed_segment_receipts_usd: Money
    key_delta_minus_confirmed_segment_usd: Money


class Proposal(Contract):
    schema_version: Literal["m14.2-late-settlement-continuation-v1"] = (
        "m14.2-late-settlement-continuation-v1"
    )
    source: Source
    approval_status: Literal["pending"] = "pending"
    review_status: Literal["review_pending"] = "review_pending"
    paid_requests_sent: Literal[0] = 0
    frozen_plan_sha256: Digest
    stopped_journal_sha256: Digest
    stopped_summary_sha256: Digest
    receipt_evidence_sha256: Digest
    recovered_prefix_sha256: Digest
    preserved_run_id: str
    endpoint: str
    model: str
    upstream_model: str
    provider_slug: str
    last_settled_request: int
    late_receipt: Generation
    active_cell: Cell
    settled_actions_replayed: int
    next_request: int
    next_policy_action: int
    first_request_sha256: Digest
    first_request_bytes: int
    remaining: tuple[Cell, ...]
    maximum_additional_requests: int
    prior_spend_usd: Money
    cumulative_cap_usd: Money
    maximum_additional_spend_usd: Money
    per_request_reservation_usd: Money
    audited_key_usage_usd: Money
    audited_byok_usage_usd: Money


def _recover_receipt(
    copy: sqlite3.Connection, before: Report, evidence: ReceiptEvidence, cell: Cell
) -> None:
    previous = _read_cancellation(copy)
    pending = copy.execute(
        "SELECT seq,assignment,response FROM turn WHERE settlement IS NULL AND response IS NOT NULL"
    ).fetchall()
    if (
        previous is None
        or _read_settlement_continuation(copy) is not None
        or before.ending.reason != "generation_settlement_unavailable"
        or before.ending.assignment_id != cell.assignment.id
        or before.usage.reserved != STOPPED_REQUEST
        or before.usage.settled != STOPPED_REQUEST - 1
        or before.held_usd != REQUEST_RESERVE_USD
        or tuple(row.status for row in before.results)
        != ("score_valid",) * 7 + ("unfinished",) + ("not_run",) * 4
        or evidence.request != STOPPED_REQUEST
        or len(pending) != 1
        or pending[0][:2] != (STOPPED_REQUEST, cell.assignment.id)
        or (before.source == "synthetic_qa_fixture") != (evidence.source == "synthetic_qa_fixture")
    ):
        raise PackError(
            "The evidence does not identify the stopped request and its retained reply."
        )
    response = Completion.model_validate_json(pending[0][2])
    receipt = evidence.generation_receipt
    validate_settlement(response.meter, receipt)
    segment = previous.segment
    if (
        evidence.response_meter != response.meter
        or (before.ending.provider_error or {}).get("generation_id") != receipt.meter.generation
        or evidence.key_byok_usage_usd != segment.preflight.key_byok_usage_usd
        or evidence.segment_key_delta_usd
        != evidence.key_usage_usd - segment.preflight.key_usage_usd
        or evidence.confirmed_segment_receipts_usd
        != before.usage.cost_usd - segment.prior_spend_usd
        or evidence.segment_key_delta_usd
        != evidence.confirmed_segment_receipts_usd + receipt.meter.cost_usd
        or evidence.key_delta_minus_confirmed_segment_usd != receipt.meter.cost_usd
        or before.usage.cost_usd + receipt.meter.cost_usd + REQUEST_RESERVE_USD > CAP
    ):
        raise PackError("The late receipt does not reconcile the stopped segment within the cap.")
    end = before.ending.model_copy(
        update={
            "account_usage_after_usd": evidence.key_usage_usd,
            "account_byok_after_usd": evidence.key_byok_usage_usd,
        }
    )
    with copy:
        copy.execute(
            "UPDATE turn SET settlement=? WHERE seq=?", (_encode(receipt), STOPPED_REQUEST)
        )
        copy.execute("UPDATE ending SET body=?", (_encode(end),))


@contextmanager
def recover(
    plan: Followup,
    tasks: dict[str, Task],
    prior_approval: cancelled.Proposal,
    stopped: Path,
    receipt_file: Path,
) -> Iterator[tuple[Proposal, sqlite3.Connection]]:
    _scope(plan)
    journal, summary = stopped / JOURNAL, stopped / "summary.json"
    for path in (stopped, journal, summary, receipt_file):
        _reject_alias(path)
    journal_sha, summary_raw = digest(_read(journal)), _read(summary)
    receipt_raw = _read(receipt_file)
    evidence = ReceiptEvidence.model_validate_json(receipt_raw)
    if (evidence.journal_sha256, evidence.summary_sha256) != (journal_sha, digest(summary_raw)):
        raise PackError("Late receipt evidence does not bind to the preserved journal and summary.")
    before = cancelled.verify_link(plan, tasks, prior_approval, stopped)
    remaining = plan.assignments[7:]
    first = remaining[0]
    with (
        closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(":memory:")) as copy,
    ):
        source.backup(copy)
        if _verify(copy, plan, tasks) != before:
            raise PackError("The stopped journal changed while it was being copied.")
        _recover_receipt(copy, before, evidence, first)
        report = _verify(copy, plan, tasks)
        env = Environment(tasks[first.assignment.task_id], report.run_id)
        history, _ = _restore_actions(copy, first.assignment.id, env)
        if (
            not report.account_reconciled
            or report.held_usd != 0
            or report.usage.reserved != report.usage.settled
            or env.frame.terminal
            or len(history) != SETTLED_ACTIONS
            or len(history) >= first.assignment.action_cap
        ):
            raise PackError("Late settlement did not restore the exact unfinished action history.")
        body = _body(plan, first, env, history)
        proposal = Proposal(
            source=report.source,
            frozen_plan_sha256=plan.sha256,
            stopped_journal_sha256=journal_sha,
            stopped_summary_sha256=digest(summary_raw),
            receipt_evidence_sha256=digest(receipt_raw),
            recovered_prefix_sha256=_prefix_sha256(copy, STOPPED_REQUEST),
            preserved_run_id=report.run_id,
            endpoint=BASE_URL + "/chat/completions",
            model=plan.route.model,
            upstream_model=plan.route.upstream_model,
            provider_slug=plan.route.provider_slug,
            last_settled_request=STOPPED_REQUEST,
            late_receipt=evidence.generation_receipt,
            active_cell=first,
            settled_actions_replayed=len(history),
            next_request=STOPPED_REQUEST + 1,
            next_policy_action=len(history) + 1,
            first_request_sha256=digest(body),
            first_request_bytes=len(body),
            remaining=remaining,
            maximum_additional_requests=min(
                plan.max_requests - STOPPED_REQUEST,
                sum(cell.assignment.action_cap for cell in remaining) - len(history),
            ),
            prior_spend_usd=report.usage.cost_usd,
            cumulative_cap_usd=CAP,
            maximum_additional_spend_usd=CAP - report.usage.cost_usd,
            per_request_reservation_usd=REQUEST_RESERVE_USD,
            audited_key_usage_usd=evidence.key_usage_usd,
            audited_byok_usage_usd=evidence.key_byok_usage_usd,
        )
        yield proposal, copy
    if digest(_read(journal)) != journal_sha or _read(summary) != summary_raw:
        raise PackError("The preserved stopped journal or summary changed.")


def _approval(proposal: Proposal) -> str:
    if APPROVED is None or digest(_json_line(proposal.model_dump(mode="json"))) != APPROVED:
        raise CollectionBlocked("late_settlement_continuation_approval_pending")
    return APPROVED


def _segment(proposal: Proposal, baseline: Preflight, copy: sqlite3.Connection) -> Segment:
    approved = _approval(proposal)
    if (
        baseline.historical_matches != _controls(copy)
        or baseline.historical_matches[0] != proposal.late_receipt
        or baseline.key_usage_usd < proposal.audited_key_usage_usd
        or baseline.key_byok_usage_usd != proposal.audited_byok_usage_usd
        or _prefix_sha256(copy, proposal.last_settled_request) != proposal.recovered_prefix_sha256
        or copy.execute("SELECT count(*) FROM turn").fetchone() != (proposal.last_settled_request,)
    ):
        raise PackError(
            "Late-settlement launch does not match the approved prefix and billing controls."
        )
    segment = Segment(
        approval_sha256=approved,
        original_journal_sha256=proposal.stopped_journal_sha256,
        prefix_sha256=proposal.recovered_prefix_sha256,
        prior_requests=proposal.last_settled_request,
        prior_spend_usd=proposal.prior_spend_usd,
        first_assignment=proposal.active_cell.assignment.id,
        first_request_sha256=proposal.first_request_sha256,
        first_request_bytes=proposal.first_request_bytes,
        preflight=baseline,
    )
    if not _fits(segment.prior_spend_usd, _launch(copy), segment):
        raise CollectionBlocked("budget_guard_stopped_before_dispatch")
    return segment


def checked_segment(
    client: FollowupClient, proposal: Proposal, copy: sqlite3.Connection
) -> Segment:
    _approval(proposal)
    baseline = preflight(client, _controls(copy))
    segment = _segment(proposal, baseline, copy)
    sleep(10)
    if client.key_usage() != (
        baseline.key_usage_usd,
        baseline.key_byok_usage_usd,
        baseline.key_remaining_usd,
    ):
        raise CollectionBlocked("saved_key_usage_changed_during_preflight")
    return segment


def collect_linked(
    plan: Followup,
    tasks: dict[str, Task],
    proposal: Proposal,
    copy: sqlite3.Connection,
    segment: Segment,
    output: Path,
    client: FollowupClient,
) -> Report:
    _scope(plan)
    previous = _read_cancellation(copy)
    if previous is None or segment != _segment(proposal, segment.preflight, copy):
        raise PackError("Late-settlement launch does not match its approved link.")
    _reject_alias(output.parent)
    output.mkdir()
    with closing(sqlite3.connect(output / JOURNAL)) as conn:
        copy.backup(conn)
        conn.execute("PRAGMA synchronous=FULL")
        with conn:
            conn.execute("CREATE TABLE settlement_continuation (body TEXT NOT NULL)")
            conn.execute("INSERT INTO settlement_continuation VALUES (?)", (_encode(segment),))
            conn.execute("DELETE FROM ending")
        _drive(conn, plan, tasks, _launch(conn), client, segment, previous.cancelled_receipt)
    result = verify(plan, tasks, output)
    with (output / "summary.json").open("xb") as stream:
        stream.write(_json_line(result.model_dump(mode="json")))
    return result


def verify_link(
    plan: Followup,
    tasks: dict[str, Task],
    proposal: Proposal,
    copy: sqlite3.Connection,
    output: Path,
) -> Report:
    journal = output / JOURNAL
    _reject_alias(output)
    _reject_alias(journal)
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        segment = _read_settlement_continuation(conn)
        if (
            segment is None
            or segment != _segment(proposal, segment.preflight, copy)
            or _read_segment(conn) != _read_segment(copy)
            or _read_cancellation(conn) != _read_cancellation(copy)
        ):
            raise PackError("Late-settlement journal does not trace to the approved continuation.")
    result = verify(plan, tasks, output)
    if _read(output / "summary.json") != _json_line(result.model_dump(mode="json")):
        raise PackError("Late-settlement summary differs from independent replay.")
    return result


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "preflight", "collect", "verify"))
    parser.add_argument("--output", type=Path, default=PROPOSAL)
    args = parser.parse_args()
    try:
        if args.command != "prepare" and APPROVED is None:
            raise CollectionBlocked("late_settlement_continuation_approval_pending")
        if args.command == "collect" and TARGET.exists():
            raise CollectionBlocked("the_late_settlement_directory_already_exists")
        parent, tasks = load(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m14/plan"),
            Path("artifacts/m12-v2/qa-final"),
        )
        plan = build(parent, tasks)
        verify_plan(plan, ROOT / "frozen-followup")
        with (
            cancelled.recovery_inputs(plan, tasks) as (prior, _),
            recover(plan, tasks, prior, cancelled.TARGET, RECEIPT) as (proposal, copy),
        ):
            if args.command == "prepare":
                _reject_alias(args.output.parent)
                if any(
                    args.output.resolve().is_relative_to(path.resolve())
                    for path in (LIVE, RESUMED, cancelled.TARGET, TARGET)
                ):
                    raise PackError("Use a new proposal directory outside the preserved journals.")
                raw = _json_line(proposal.model_dump(mode="json"))
                _write_tree(
                    args.output,
                    {
                        "proposal.json": raw,
                        "SHA256SUMS": f"{digest(raw)}  proposal.json\n".encode(),
                    },
                )
                print(
                    f"Request {proposal.next_request} prepared with "
                    f"{proposal.settled_actions_replayed} retained actions."
                )
                return
            if args.command != "verify":
                client = FollowupClient(getenv("OPENROUTER_API_KEY", ""))
                segment = checked_segment(client, proposal, copy)
                print(
                    f"Verified key headroom USD {segment.preflight.key_remaining_usd}.", flush=True
                )
                if args.command == "preflight":
                    return
                collect_linked(plan, tasks, proposal, copy, segment, TARGET, client)
            report = verify_link(plan, tasks, proposal, copy, TARGET)
        print(f"Settled USD {report.usage.cost_usd}; held USD {report.held_usd}.")
        if report.ending.reason or not report.account_reconciled:
            raise SystemExit(2)
    except (OSError, ValueError, sqlite3.Error, CollectionBlocked) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
