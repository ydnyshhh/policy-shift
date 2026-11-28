"""Reconcile the M14.2 key-usage gap and prepare approval evidence offline."""

import csv
import io
import re
from argparse import ArgumentParser
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import AwareDatetime

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _json_line, _read, _write_tree
from policyshift.procedural.spec import digest
from policyshift.research.followup import build
from policyshift.research.followup import verify as verify_plan
from policyshift.research.followup_live import LIVE, ROOT
from policyshift.research.followup_recovery import BillingAudit, Proposal, prepare
from policyshift.runner.plan import read_json
from policyshift.study.plan import load
from policyshift.study_live.recovery import Money

GENERATION_ID = re.compile(r"gen-(\d{10})-[A-Za-z0-9_-]+")


class ActivityReceipt(Contract):
    generation_id: str
    created_at: AwareDatetime
    provider: str
    model: str
    tokens_exported: int
    cost_usd: Money
    cancelled: bool | None
    finish_reason: str | None


class Window(Contract):
    cutoff_utc: AwareDatetime
    generation_count: int
    unmatched_key_usage_usd: Money
    non_journal_generation_cost_usd: Money
    residual_usd: Decimal


class Comparison(Contract):
    schema_version: Literal["m14.2-activity-billing-comparison-v1"]
    source: Literal["user_activity_export_and_openrouter_generation_metadata"]
    review_status: Literal["review_pending"]
    csv_sha256: Digest
    billing_audit_sha256: Digest
    csv_generation_count: int
    journal_generations_found: int
    candidate_generation_count: int
    generation_receipts: tuple[ActivityReceipt, ...]
    http_errors: tuple[dict[str, object], ...]
    window_totals: tuple[Window, ...]
    paid_requests_sent: Literal[0]


class ApprovalProposal(Contract):
    schema_version: Literal["m14.2-attributed-continuation-v1"] = "m14.2-attributed-continuation-v1"
    review_status: Literal["review_pending"] = "review_pending"
    approval_status: Literal["pending"] = "pending"
    historical_billing_status: Literal["attributed"] = "attributed"
    paid_requests_sent: Literal[0] = 0
    stopped_prefix: Proposal
    activity_csv_sha256: Digest
    activity_receipts_sha256: Digest
    original_gap: Window
    latest_audited_gap: Window
    non_journal_providers: tuple[str, ...]
    maximum_additional_spend_usd: Money


def _epoch(identifier: str) -> int:
    match = GENERATION_ID.fullmatch(identifier)
    if match is None:
        raise PackError("Activity generation identifier has no supported timestamp prefix.")
    return int(match[1])


def _csv_tokens(raw: bytes) -> dict[str, int]:
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    if reader.fieldnames != ["created_at__day", "api_key_id", "generation_id", "tokens_total"]:
        raise PackError("Use a generation-ID Activity CSV for the saved inference key.")
    inventory: dict[str, int] = {}
    for row in reader:
        identifier = row["generation_id"]
        _epoch(identifier)
        if row["api_key_id"] != "project-key" or identifier in inventory:
            raise PackError("Activity CSV contains a different key or a duplicate generation.")
        inventory[identifier] = int(row["tokens_total"])
    return inventory


def attribute(
    proposal: Proposal, audit_raw: bytes, csv_raw: bytes, comparison_raw: bytes
) -> ApprovalProposal:
    audit = BillingAudit.model_validate_json(audit_raw)
    comparison = Comparison.model_validate_json(comparison_raw)
    if (
        digest(audit_raw) != comparison.billing_audit_sha256
        or digest(audit_raw) != proposal.billing_audit_sha256
        or digest(csv_raw) != comparison.csv_sha256
        or comparison.http_errors
        or proposal.source != "openrouter_model_episode"
    ):
        raise PackError("Activity receipts do not bind to the verified export and stopped prefix.")
    inventory = _csv_tokens(csv_raw)
    journal: set[str] = set()
    dates: list[datetime] = []
    for entry in audit.rechecked:
        invoice = entry.get("invoice")
        date = entry.get("created_at")
        meter = invoice.get("meter") if isinstance(invoice, dict) else None
        identifier = meter.get("generation") if isinstance(meter, dict) else None
        if not isinstance(identifier, str) or not isinstance(date, str):
            raise PackError("Billing audit does not include a timestamped follow-up receipt.")
        created = datetime.fromisoformat(date)
        if created.utcoffset() is None or int(created.timestamp()) != _epoch(identifier):
            raise PackError("A follow-up receipt has inconsistent generation timestamps.")
        journal.add(identifier)
        dates.append(created)
    if (
        len(inventory) != comparison.csv_generation_count
        or journal - inventory.keys()
        or len(journal) != comparison.journal_generations_found
        or len(journal) != proposal.recovered_requests
    ):
        raise PackError("Activity export does not contain all verified follow-up generations.")
    start = min(dates)
    end = datetime.fromisoformat(audit.observed_at_utc)
    if end.utcoffset() is None or end < start:
        raise PackError("Invalid Activity audit cutoff.")
    expected = {
        identifier
        for identifier in inventory.keys() - journal
        if int(start.timestamp()) <= _epoch(identifier) <= int(end.timestamp())
    }
    receipts = comparison.generation_receipts
    if (
        {r.generation_id for r in receipts} != expected
        or len(receipts) != len(expected)
        or len(expected) != comparison.candidate_generation_count
        or any(
            int(r.created_at.timestamp()) != _epoch(r.generation_id)
            or r.tokens_exported != inventory[r.generation_id]
            for r in receipts
        )
    ):
        raise PackError("Receipts do not cover the distinct non-journal generations in the window.")

    by_cutoff: dict[datetime, Window] = {}
    for window in comparison.window_totals:
        included = [r for r in receipts if start <= r.created_at <= window.cutoff_utc]
        cost = sum((r.cost_usd for r in included), Decimal(0))
        if (
            window.cutoff_utc in by_cutoff
            or len(included) != window.generation_count
            or cost != window.non_journal_generation_cost_usd
            or window.unmatched_key_usage_usd - cost != window.residual_usd
        ):
            raise PackError("Activity receipt totals disagree with the recorded billing windows.")
        by_cutoff[window.cutoff_utc] = window
    latest = by_cutoff.get(end)
    original = by_cutoff.get(datetime.fromisoformat("2026-11-28T20:15:20.359698Z"))
    if (
        latest is None
        or latest.residual_usd != 0
        or latest.unmatched_key_usage_usd != audit.unattributed_usd
        or original is None
        or original.unmatched_key_usage_usd != Decimal("0.050341200")
        or original.residual_usd != 0
    ):
        raise PackError("An audited billing gap remains unattributed.")
    return ApprovalProposal(
        stopped_prefix=proposal,
        activity_csv_sha256=comparison.csv_sha256,
        activity_receipts_sha256=digest(comparison_raw),
        original_gap=original,
        latest_audited_gap=latest,
        non_journal_providers=tuple(sorted({r.provider for r in receipts})),
        maximum_additional_spend_usd=proposal.remaining_cap_based_on_receipts_usd,
    )


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--activity-csv", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(LIVE.resolve()):
        raise PackError("Choose a fresh proposal directory outside the original run.")
    parent, tasks = load(
        Path("artifacts/m12-v2/dataset"),
        Path("artifacts/m14/plan"),
        Path("artifacts/m12-v2/qa-final"),
    )
    plan = build(parent, tasks)
    verify_plan(plan, ROOT / "frozen-followup")
    audit = ROOT / "followup-billing-audit.json"
    with TemporaryDirectory() as scratch:
        stopped = prepare(
            plan,
            tasks,
            LIVE,
            ROOT / "followup-read-only-reconciliation.json",
            audit,
            Path(scratch) / "prefix",
        )
        result = attribute(
            stopped,
            read_json(audit),
            _read(args.activity_csv),
            read_json(ROOT / "followup-activity-reconciliation.json"),
        )
    raw = _json_line(result.model_dump(mode="json"))
    _write_tree(
        args.output,
        {"proposal.json": raw, "SHA256SUMS": f"{digest(raw)}  proposal.json\n".encode()},
    )
    print(f"Historical gap attributed. Request {stopped.next_request.ordinal} approval pending.")


if __name__ == "__main__":
    main()
