"""Prepare the stopped M14.2 follow-up for review without dispatching any requests."""

import sqlite3
from argparse import ArgumentParser
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _json_line, _read, _reject_alias, _write_tree
from policyshift.procedural.spec import digest
from policyshift.research.followup import Cell, Followup, build
from policyshift.research.followup import verify as verify_plan
from policyshift.research.followup_live import (
    JOURNAL,
    LIVE,
    ROOT,
    Launch,
    Source,
    _body,
    _scope,
    _verify,
)
from policyshift.runner.environment import Environment, Task
from policyshift.runner.plan import read_json
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD
from policyshift.study.plan import load
from policyshift.study_live.collection import Ending, _encode
from policyshift.study_live.recovery import Money
from policyshift.study_live.settlement import CAP, Completion, Generation, validate_settlement

ORIGINAL_REQUESTS = 34


class LateReceipt(Contract):
    schema_version: Literal["m14.2-read-only-reconciliation-v1"]
    source: Literal["openrouter_generation_and_key_metadata", "synthetic_qa_fixture"]
    review_status: Literal["review_pending"]
    plan_sha256: Digest
    original_journal_sha256: Digest
    original_summary_sha256: Digest
    request_seq: int
    assignment: Digest
    settlement: Generation
    reconciled_spend_usd: Money
    key_usage_delta_usd: Money
    key_remaining_usd: Money
    account_reconciled: bool
    held_usd: Money
    paid_requests_sent_by_reconciliation: Literal[0]


class BillingAudit(Contract):
    schema_version: Literal["m14.2-usage-audit-v1"]
    source: Literal["openrouter_read_only_metadata", "synthetic_qa_fixture"]
    review_status: Literal["review_pending"]
    observed_at_utc: str
    plan_sha256: Digest
    journal_sha256: Digest
    reconciliation_sha256: Digest
    key_usage_after_usd: Money
    key_byok_after_usd: Money
    key_remaining_usd: Money
    key_usage_delta_usd: Money
    verified_generation_spend_usd: Money
    unattributed_usd: Money
    activity_http_status: int
    rechecked: tuple[dict[str, JsonValue], ...]
    errors: tuple[dict[str, JsonValue], ...]
    paid_requests_sent: Literal[0]


class NextRequest(Contract):
    ordinal: int
    logical_action: Literal[1] = 1
    cell: Cell
    body_sha256: Digest
    body_bytes: int


class Proposal(Contract):
    schema_version: Literal["m14.2-continuation-proposal-v1"] = "m14.2-continuation-proposal-v1"
    approval_status: Literal["pending"] = "pending"
    review_status: Literal["review_pending"] = "review_pending"
    paid_requests_sent: Literal[0] = 0
    source: Source
    frozen_plan_sha256: Digest
    original_journal_sha256: Digest
    original_summary_sha256: Digest
    reconciliation_sha256: Digest
    billing_audit_sha256: Digest
    preserved_run_id: str
    verified_spend_usd: Money
    key_usage_delta_usd: Money
    unattributed_usd: Money
    billing_status: Literal["matched", "unreconciled"]
    last_verified_key_headroom_usd: Money
    cumulative_cap_usd: Money
    remaining_cap_based_on_receipts_usd: Money
    provisional_remaining_cap_including_unattributed_usd: Money
    per_request_reservation_usd: Money
    recovered_requests: int
    maximum_additional_requests: int
    remaining: tuple[Cell, ...]
    next_request: NextRequest


def _check_audit(copy: sqlite3.Connection, proof: BillingAudit, launch: Launch) -> None:
    expected = {
        seq: Generation.model_validate_json(raw)
        for seq, raw in copy.execute("SELECT seq,settlement FROM turn")
    }
    observed: dict[int, Generation] = {}
    for entry in proof.rechecked:
        seq = entry.get("request")
        invoice = entry.get("invoice")
        if type(seq) is not int or seq in observed or not isinstance(invoice, dict):
            raise PackError("Billing audit has a duplicate request or lacks a generation invoice.")
        observed[seq] = Generation.model_validate_json(_json_line(invoice))
    actual_delta = proof.key_usage_after_usd - launch.preflight.key_usage_usd
    if (
        observed != expected
        or proof.errors
        or actual_delta != proof.key_usage_delta_usd
        or actual_delta - proof.verified_generation_spend_usd != proof.unattributed_usd
    ):
        raise PackError("Billing audit disagrees with the recovered journal or launch baseline.")


def prepare(
    plan: Followup,
    tasks: dict[str, Task],
    original: Path,
    receipt_file: Path,
    audit_file: Path,
    output: Path,
) -> Proposal:
    """Recover a read-only prefix and bind its first untouched assignment."""
    _scope(plan)
    if output.resolve().is_relative_to(original.resolve()):
        raise PackError("Use a fresh proposal directory outside the original run.")
    _reject_alias(original)
    journal, summary_file = original / JOURNAL, original / "summary.json"
    journal_hash = digest(_read(journal))
    summary_raw = _read(summary_file)
    summary_hash = digest(summary_raw)
    raw_receipt, raw_audit = read_json(receipt_file), read_json(audit_file)
    receipt_hash, audit_hash = digest(raw_receipt), digest(raw_audit)
    receipt = LateReceipt.model_validate_json(raw_receipt)
    audit = BillingAudit.model_validate_json(raw_audit)
    if (
        receipt.original_journal_sha256 != journal_hash
        or receipt.original_summary_sha256 != summary_hash
        or receipt.plan_sha256 != plan.sha256
        or audit.plan_sha256 != plan.sha256
        or audit.journal_sha256 != journal_hash
        or audit.reconciliation_sha256 != receipt_hash
        or receipt.held_usd != 0
    ):
        raise PackError("Recovery evidence does not bind to the preserved run.")

    with (
        closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(":memory:")) as copy,
    ):
        if source.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise PackError("Original follow-up journal failed its integrity check.")
        source.backup(copy)
        before = _verify(copy, plan, tasks)
        if (
            _json_line(before.model_dump(mode="json")) != summary_raw
            or before.ending.reason != "generation_settlement_unavailable"
            or before.usage.reserved != ORIGINAL_REQUESTS
            or before.held_usd != REQUEST_RESERVE_USD
            or receipt.request_seq != ORIGINAL_REQUESTS
            or receipt.assignment != before.ending.assignment_id
        ):
            raise PackError("The original journal does not reproduce the approved stop point.")
        pending = copy.execute(
            "SELECT seq,assignment,response FROM turn WHERE settlement IS NULL"
        ).fetchall()
        if len(pending) != 1 or pending[0][:2] != (receipt.request_seq, receipt.assignment):
            raise PackError("Delayed receipt does not match the held request.")
        saved = Completion.model_validate_json(pending[0][2])
        validate_settlement(saved.meter, receipt.settlement)
        launch = Launch.model_validate_json(copy.execute("SELECT body FROM launch").fetchone()[0])
        fixture = launch.source == "synthetic_qa_fixture"
        if fixture != (receipt.source == "synthetic_qa_fixture") or fixture != (
            audit.source == "synthetic_qa_fixture"
        ):
            raise PackError("Recovery evidence and journal have different provenance.")
        end = Ending.model_validate(
            {
                **before.ending.model_dump(),
                "account_usage_after_usd": audit.key_usage_after_usd,
                "account_byok_after_usd": audit.key_byok_after_usd,
            }
        )
        with copy:
            copy.execute(
                "UPDATE turn SET settlement=? WHERE seq=?",
                (_encode(receipt.settlement), receipt.request_seq),
            )
            copy.execute("UPDATE ending SET body=?", (_encode(end),))
        _check_audit(copy, audit, launch)
        report = _verify(copy, plan, tasks)

    if (
        report.usage.settled != ORIGINAL_REQUESTS
        or report.held_usd != 0
        or report.usage.cost_usd != before.usage.cost_usd + receipt.settlement.meter.cost_usd
        or report.usage.cost_usd != receipt.reconciled_spend_usd
        or report.usage.cost_usd != audit.verified_generation_spend_usd
        or tuple(row.status for row in report.results) != ("score_valid",) * 2 + ("not_run",) * 10
        or report.usage.cost_usd > CAP
    ):
        raise PackError("Recovered prefix does not contain two finished and ten untouched cells.")
    if digest(_read(journal)) != journal_hash or _read(summary_file) != summary_raw:
        raise PackError("Original follow-up evidence changed during recovery.")
    remaining = plan.assignments[2:]
    first = remaining[0]
    env = Environment(tasks[first.assignment.task_id], report.run_id)
    body = _body(plan, first, env, [])
    proposal = Proposal(
        source=report.source,
        frozen_plan_sha256=plan.sha256,
        original_journal_sha256=journal_hash,
        original_summary_sha256=summary_hash,
        reconciliation_sha256=receipt_hash,
        billing_audit_sha256=audit_hash,
        preserved_run_id=report.run_id,
        verified_spend_usd=report.usage.cost_usd,
        key_usage_delta_usd=audit.key_usage_delta_usd,
        unattributed_usd=audit.unattributed_usd,
        billing_status="matched" if report.account_reconciled else "unreconciled",
        last_verified_key_headroom_usd=audit.key_remaining_usd,
        cumulative_cap_usd=CAP,
        remaining_cap_based_on_receipts_usd=CAP - report.usage.cost_usd,
        provisional_remaining_cap_including_unattributed_usd=max(
            CAP - max(audit.key_usage_delta_usd, report.usage.cost_usd), Decimal(0)
        ),
        per_request_reservation_usd=REQUEST_RESERVE_USD,
        recovered_requests=report.usage.settled,
        maximum_additional_requests=sum(cell.assignment.action_cap for cell in remaining),
        remaining=remaining,
        next_request=NextRequest(
            ordinal=report.usage.reserved + 1,
            cell=first,
            body_sha256=digest(body),
            body_bytes=len(body),
        ),
    )
    content = {
        "proposal.json": _json_line(proposal.model_dump(mode="json")),
        "replayed-prefix.json": _json_line(report.model_dump(mode="json")),
    }
    content["SHA256SUMS"] = "".join(
        f"{digest(raw)}  {name}\n" for name, raw in sorted(content.items())
    ).encode()
    _write_tree(output, content)
    return proposal


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    parent, tasks = load(
        Path("artifacts/m12-v2/dataset"),
        Path("artifacts/m14/plan"),
        Path("artifacts/m12-v2/qa-final"),
    )
    plan = build(parent, tasks)
    verify_plan(plan, ROOT / "frozen-followup")
    result = prepare(
        plan,
        tasks,
        LIVE,
        ROOT / "followup-read-only-reconciliation.json",
        ROOT / "followup-billing-audit.json",
        args.output,
    )
    print(f"Prepared request {result.next_request.ordinal}. Billing {result.billing_status}.")


if __name__ == "__main__":
    main()
