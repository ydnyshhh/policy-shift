"""Bind an itemized billing change to the approved request 56 continuation."""

import argparse
import json
import os
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import Money
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import request56
from policyshift.m17_live.continuation import ROOT
from policyshift.m17_live.preflight import Billing, LiveClient, matched_billing
from policyshift.m17_live.request11_resume import Row, _export
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.study_live.settlement import Generation

PACKET = ROOT / "phase-a-request-56-attributed"
CSV = ROOT / "phase-a-request-56-activity.csv"
EVIDENCE = ROOT / "phase-a-request-56-activity-receipts.json"
PRECHECK = ROOT / "phase-a-request-56-live-precheck.json"
ORIGINAL = "32f7227c33dfe3afd6f59da8f8395436cc3a41f380ddd537b75a0122c4a07b6b"
WINDOW_START = datetime(2026, 11, 29, 15, 30, 1, tzinfo=UTC)


class Sample(Contract):
    checked_at: AwareDatetime
    billing: Billing


class Evidence(Contract):
    schema_version: Literal["m17-request56-attribution-evidence-1"]
    review_status: Literal["review_pending"]
    paid_calls: Literal[0]
    original_proposal_sha256: Digest
    precheck_sha256: Digest
    csv_sha256: Digest
    export_cutoff_utc: AwareDatetime
    outside_usd: Money
    receipts: tuple[Row, ...]
    closing_samples: tuple[Sample, Sample]


class Packet(request56.Proposal):
    binding_version: Literal["m17-request56-attributed-1"] = "m17-request56-attributed-1"
    original_proposal_sha256: Digest = ORIGINAL
    attribution_launcher_sha256: Digest
    attribution_evidence_sha256: Digest
    activity_csv_sha256: Digest
    outside_usd: Money
    outside_generations: int


def reconcile(
    original: request56.Proposal,
    evidence: Evidence,
    csv: bytes,
    study: dict[str, Generation],
    historical: set[str],
) -> tuple[Billing, int]:
    rows = {r.generation_id: (r.key_label, r.cost_usd) for r in evidence.receipts}
    if (
        len(rows) != len(evidence.receipts)
        or digest(csv) != evidence.csv_sha256
        or _export(csv) != rows
        or set(rows) & historical != set(study)
        or {key for key, _ in rows.values()} != {"project-key"}
    ):
        raise PackError("Activity rows disagree with the independent receipts or historical IDs.")
    outside = []
    for receipt in evidence.receipts:
        if not WINDOW_START <= receipt.created_at <= evidence.export_cutoff_utc:
            raise PackError("A receipt falls outside the checked billing window.")
        previous = study.get(receipt.generation_id)
        if previous is None:
            if receipt.provider != "Moonshot AI":
                raise PackError("An outside-study receipt has an unverified provider.")
            outside.append(receipt)
        elif (
            receipt.provider,
            receipt.model,
            receipt.prompt_tokens,
            receipt.completion_tokens,
            receipt.cost_usd,
        ) != (
            previous.provider,
            previous.model,
            previous.meter.prompt,
            previous.meter.completion,
            previous.meter.cost_usd,
        ):
            raise PackError("A historical study receipt differs from the retained evidence.")
    first, second = evidence.closing_samples
    total = sum((r.cost_usd for r in outside), Decimal(0))
    if (
        not outside
        or total != evidence.outside_usd
        or first.checked_at < evidence.export_cutoff_utc
        or (second.checked_at - first.checked_at).total_seconds() < 4
        or first.billing != second.billing
        or not matched_billing(
            request56.normalized_billing(original.observed_billing),
            request56.normalized_billing(second.billing),
            total,
        )
    ):
        raise PackError("Outside-study receipts do not reconcile both stable billing counters.")
    return second.billing, len(outside)


def prepare(plan: Plan, cases: dict[str, Case]) -> request56.Recovery:
    recovery = request56.prepare(plan, cases)
    original = _read(request56.PACKET / "proposal.json")
    raw = _read(EVIDENCE)
    csv = _read(CSV)
    precheck = _read(PRECHECK)
    evidence = Evidence.model_validate_json(raw)
    observed = json.loads(precheck)
    if (
        digest(original) != ORIGINAL
        or encode(recovery.proposal) != original
        or evidence.original_proposal_sha256 != ORIGINAL
        or evidence.precheck_sha256 != digest(precheck)
        or observed["approved_proposal_sha256"] != ORIGINAL
        or observed["paid_calls"] != 0
        or evidence.export_cutoff_utc != datetime.fromisoformat(observed["checked_at"])
        or evidence.outside_usd != Decimal(observed["key_usage_delta_from_archive_usd"])
        or evidence.outside_usd != Decimal(observed["account_usage_delta_from_archive_usd"])
    ):
        raise PackError("The attribution does not bind the original request 56 preparation.")
    historical = (
        recovery.state.seen
        | set(_export(_read(ROOT / "phase-a-request-11-post-stop-activity-fixed-window.csv")))
        | set(_export(_read(ROOT / "phase-a-request-11-full-activity.csv")))
    )
    study = {
        t.settlement.generation.meter.generation: t.settlement.generation
        for turns in recovery.state.grouped.values()
        for t in turns
        if 51 <= t.physical <= 55 and t.settlement is not None
    }
    counter, count = reconcile(recovery.proposal, evidence, csv, study, historical)
    recovery.proposal = Packet.model_validate(
        {
            **recovery.proposal.model_dump(),
            "observed_billing": counter,
            "attribution_launcher_sha256": digest(_read(Path(__file__))),
            "attribution_evidence_sha256": digest(raw),
            "activity_csv_sha256": digest(csv),
            "outside_usd": evidence.outside_usd,
            "outside_generations": count,
        }
    )
    return recovery


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "check", "resume", "verify"))
    parser.add_argument("--approved-sha256")
    args = parser.parse_args()
    try:
        if args.mode == "resume":
            request56._require_approval(args.approved_sha256)
            if request56.TARGET.exists():
                raise PackError("The request 56 continuation already has a local journal.")
        plan, cases = load_inputs(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m12-v2/qa-final"),
            Path("configs/experiments/m17-wafer-historical.json"),
        )
        verify_plan(plan, ROOT / "plan")
        recovery = prepare(plan, cases)
        raw = encode(recovery.proposal)
        sha = digest(raw)
        files = {"proposal.json": raw, "SHA256SUMS": f"{sha}  proposal.json\n".encode()}
        if args.mode == "prepare" and not PACKET.exists():
            _write_tree(PACKET, files)
        _inventory(PACKET, set(files))
        if any(_read(PACKET / name) != content for name, content in files.items()):
            raise PackError("The attributed request 56 proposal differs from its replay.")
        if args.mode in ("prepare", "check"):
            print(f"Verified attributed request 56 proposal {sha}")
            return 0
        if args.mode == "resume":
            request56._require_approval(sha)
            request56._collect(
                plan, cases, recovery, LiveClient(os.environ.get("OPENROUTER_API_KEY", ""))
            )
            recovery = prepare(plan, cases)
        report = request56.verify_segment(plan, cases, recovery)
        path = request56.TARGET / "summary.json"
        if args.mode == "resume":
            with path.open("xb") as out:
                out.write(encode(report))
        elif path.is_file() and _read(path) != encode(report):
            raise PackError("The stored request 56 summary differs from independent replay.")
        print(f"Request 56 segment {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 56 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
