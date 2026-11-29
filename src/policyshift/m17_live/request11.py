"""Read-only preparation for M17.1 request 11 while billing attribution is pending."""

import argparse
import json
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import Money
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live.collection import Launch, _read_segment, _scan
from policyshift.m17_live.continuation import (
    LINK_ROOT,
    PROPOSAL_ROOT,
    ROOT,
    BillingSample,
    Link,
    _verify_documents,
    prepare,
    verify_link,
)
from policyshift.m17_live.preflight import CAP, MAX_REQUESTS, Billing, LookupEvent, RouteEvidence
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest

JOURNAL_SHA = "e2e6d55e3cd3867920d19faf60636ed19726755e79dfe27001701e335134f033"
SUMMARY_SHA = "540d407f0471d36adde10780a1572e4d309663cbf07a8e1b4217be9efd345f27"
STOP_AUDIT_SHA = "8ba16f9899db1e1bf8aa09ad2756f172ad1104985bd443d4a5053e25f85c3c39"
PROBE_SHA = "1b92054d26318629286140ff10bb8a882601b36ee9bddc3cef2087c6641b9c5f"
DRAFT_ROOT = ROOT / "phase-a-request-11-draft"


class Window(Contract):
    cutoff_utc: AwareDatetime
    key_delta_usd: Money
    account_delta_usd: Money
    matched_request_10_usd: Money
    unattributed_usd: Money


class Draft(Contract):
    schema_version: Literal["m17-phase-a-request-11-draft-1"] = "m17-phase-a-request-11-draft-1"
    status: Literal["blocked_on_itemized_billing"] = "blocked_on_itemized_billing"
    review_status: Literal["review_pending"] = "review_pending"
    paid_calls: Literal[0] = 0
    authorized_additional_usd: Literal[0] = 0
    plan_sha256: Digest
    original_journal_sha256: Digest
    original_summary_sha256: Digest
    linked_journal_sha256: Digest
    linked_summary_sha256: Digest
    request_10_proposal_sha256: Digest
    request_10_audit_sha256: Digest
    latest_probe_sha256: Digest
    route: RouteEvidence
    active_assignment_id: Digest
    settled_actions: Literal[10] = 10
    next_physical: Literal[11] = 11
    next_logical: Literal[11] = 11
    next_request_sha256: Digest
    next_request_bytes: int
    maximum_new_reservations: int
    settled_usd: Money
    held_usd: Money
    cap_usd: Money
    receipt_based_remaining_usd: Money
    reserve_usd: Money
    linked_billing_baseline_utc: AwareDatetime
    original_gap: Window
    latest_gap: Window
    gap_growth_usd: Money


def _window(baseline: Billing, current: Billing, amount: Decimal, cutoff: datetime) -> Window:
    key = current.key_usage_usd - baseline.key_usage_usd
    account = current.account_usage_usd - baseline.account_usage_usd
    if (
        key != account
        or key < amount
        or current.account_credits_usd != baseline.account_credits_usd
        or current.key_limit_usd != baseline.key_limit_usd
        or current.key_byok_usage_usd != baseline.key_byok_usage_usd
    ):
        raise PackError("The paired usage counters do not support a common attribution window.")
    return Window(
        cutoff_utc=cutoff,
        key_delta_usd=key,
        account_delta_usd=account,
        matched_request_10_usd=amount,
        unattributed_usd=key - amount,
    )


def _bound_json(path: Path, expected: str) -> dict[str, object]:
    raw = _read(path)
    if digest(raw) != expected:
        raise PackError(f"Preserved evidence differs from its pinned fingerprint: {path.name}")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise PackError(f"The expected billing evidence is an object: {path.name}")
    return value


def _billing_windows(link: Link, amount: Decimal) -> tuple[Window, Window]:
    audit = _bound_json(ROOT / "phase-a-request-10-post-stop-audit.json", STOP_AUDIT_SHA)
    probe = _bound_json(ROOT / "phase-a-request-11-read-only-probe.json", PROBE_SHA)
    if (
        audit.get("linked_journal_sha256") != JOURNAL_SHA
        or audit.get("linked_summary_sha256") != SUMMARY_SHA
        or audit.get("proposal_sha256") != link.proposal_sha256
        or audit.get("request") != 10
        or audit.get("additional_dispatches") != 0
        or audit.get("stable_after_samples") is not True
        or probe.get("prior_audit_sha256") != STOP_AUDIT_SHA
        or probe.get("paid_calls") != 0
        or probe.get("stable_samples") is not True
    ):
        raise PackError("The billing samples do not bind to the preserved stop.")
    samples, latest_samples = audit.get("samples"), probe.get("samples")
    if (
        not isinstance(samples, list)
        or len(samples) < 2
        or (not isinstance(latest_samples, list) or len(latest_samples) != 2)
    ):
        raise PackError("Both billing windows need repeated samples.")
    first, second = (
        BillingSample.model_validate_json(json.dumps(sample)) for sample in samples[-2:]
    )
    latest_a, latest_b = (
        Billing.model_validate_json(json.dumps(sample)) for sample in latest_samples
    )
    if first.billing != second.billing or latest_a != latest_b:
        raise PackError("Key and account amounts changed during a billing observation.")
    oldest = _window(link.fresh_billing, second.billing, amount, second.at_utc)
    latest = _window(
        link.fresh_billing, latest_b, amount, datetime.fromisoformat(str(probe["checked_at_utc"]))
    )
    if (
        oldest.unattributed_usd != Decimal("0.035170200")
        or latest.cutoff_utc <= oldest.cutoff_utc
        or latest.unattributed_usd < oldest.unattributed_usd
    ):
        raise PackError("The original gap and latest counter observation are inconsistent.")
    return oldest, latest


def build_draft(plan: Plan, cases: dict[str, Case]) -> Draft:
    recovery = prepare(plan, cases)
    _verify_documents(PROPOSAL_ROOT, recovery)
    report = verify_link(plan, cases, recovery, LINK_ROOT)
    raw_sha, metadata, rows = _read_segment(LINK_ROOT)
    summary = _read(LINK_ROOT / "summary.json")
    if (
        raw_sha != JOURNAL_SHA
        or report.journal_sha256 != JOURNAL_SHA
        or digest(summary) != SUMMARY_SHA
        or summary != encode(report)
        or report.ending.reason != "unattributed_usage_or_billing_change"
        or report.account_reconciled
        or report.held_usd != 0
        or report.dispatch_markers != 10
        or report.logical_actions != 10
        or len(rows) != 1
        or rows[0][0] != 10
    ):
        raise PackError("Preserve the exact independently verified linked stop before preparation.")
    run = Launch.model_validate_json(metadata["launch"])
    link = Link.model_validate_json(metadata["link"])
    _scan(plan, cases, run, rows, recovery.state, first_request_sha256=link.first_request_sha256)
    last = recovery.state.last
    if last is None or last.settlement is None or last.response is None:
        raise PackError("Request 10 must retain the settled response and matching receipt.")
    audit = _bound_json(ROOT / "phase-a-request-10-post-stop-audit.json", STOP_AUDIT_SHA)
    lookups = audit.get("lookup_events")
    if not isinstance(lookups, list) or not lookups:
        raise PackError("The independent request 10 re-fetch is missing.")
    fetched = LookupEvent.model_validate_json(json.dumps(lookups[-1]))
    if fetched.receipt != last.settlement.generation:
        raise PackError("The independently re-fetched request 10 receipt differs from the journal.")
    amount = fetched.receipt.meter.cost_usd
    original_gap, latest_gap = _billing_windows(link, amount)
    current = recovery.state.drivers[last.assignment_id]
    if (
        len(current.steps) != 10
        or current.frame.terminal
        or recovery.state.settled != report.settled_usd
        or report.settled_usd != link.prior_spend_usd + amount
    ):
        raise PackError("The settled prefix did not restore the exact unfinished action state.")
    body = current.request(plan)
    return Draft(
        plan_sha256=plan.sha256,
        original_journal_sha256=link.parent_journal_sha256,
        original_summary_sha256=link.parent_summary_sha256,
        linked_journal_sha256=JOURNAL_SHA,
        linked_summary_sha256=SUMMARY_SHA,
        request_10_proposal_sha256=link.proposal_sha256,
        request_10_audit_sha256=STOP_AUDIT_SHA,
        latest_probe_sha256=PROBE_SHA,
        route=run.preflight.route,
        active_assignment_id=last.assignment_id,
        next_request_sha256=digest(body),
        next_request_bytes=len(body),
        maximum_new_reservations=MAX_REQUESTS - 10,
        settled_usd=report.settled_usd,
        held_usd=report.held_usd,
        cap_usd=CAP,
        receipt_based_remaining_usd=CAP - report.settled_usd,
        reserve_usd=plan.historical_request_reserve_usd,
        linked_billing_baseline_utc=run.preflight.checked_at,
        original_gap=original_gap,
        latest_gap=latest_gap,
        gap_growth_usd=latest_gap.unattributed_usd - original_gap.unattributed_usd,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "verify"))
    args = parser.parse_args()
    try:
        plan, cases = load_inputs(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m12-v2/qa-final"),
            Path("configs/experiments/m17-wafer-historical.json"),
        )
        verify_plan(plan, ROOT / "plan")
        draft = build_draft(plan, cases)
        raw = encode(draft)
        checksum = digest(raw)
        expected = {"draft.json": raw, "SHA256SUMS": f"{checksum}  draft.json\n".encode()}
        if args.mode == "prepare":
            _write_tree(DRAFT_ROOT, expected)
        else:
            _inventory(DRAFT_ROOT, set(expected))
            if any(_read(DRAFT_ROOT / name) != data for name, data in expected.items()):
                raise PackError("The saved draft differs from the independent replay and counters.")
        print(
            f"Request 11 offline draft {checksum} · ten settled actions · "
            "billing attribution pending"
        )
        return 0
    except (PackError, OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Request 11 preparation blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
