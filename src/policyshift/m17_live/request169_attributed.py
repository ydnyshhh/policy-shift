"""Bind a verified outside charge to the approved request 169 continuation."""

import argparse
import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import request169
from policyshift.m17_live.continuation import ROOT
from policyshift.m17_live.preflight import Billing, LiveClient, matched_billing
from policyshift.m17_live.request11_resume import Row, _export
from policyshift.m17_live.request56 import normalized_billing
from policyshift.m17_live.request56_attributed import Sample
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest

ORIGINAL = "c1fb8454b7b45b14bc1157e27715727e5971a958309ddf4d5998ae108a4ef619"
WINDOW_START = datetime(2026, 11, 29, 17, 4, 53, tzinfo=UTC)
PACKET = ROOT / "phase-a-request-169-attributed"
CSV = ROOT / "phase-a-request-169-launch-activity.csv"
COUNTER = ROOT / "phase-a-request-169-post-preflight-counter.json"
EVIDENCE = ROOT / "phase-a-request-169-launch-attribution.json"


class Evidence(Contract):
    schema_version: Literal["m17-request169-launch-attribution-1"]
    review_status: Literal["review_pending"]
    paid_calls: Literal[0]
    original_proposal_sha256: Digest
    activity_csv_sha256: Digest
    counter_sha256: Digest
    receipt: Row
    samples: tuple[Sample, Sample]


class Packet(request169.Proposal):
    binding_version: Literal["m17-request169-attributed-1"] = "m17-request169-attributed-1"
    original_proposal_sha256: Digest = ORIGINAL
    attribution_launcher_sha256: Digest
    launch_attribution_sha256: Digest
    outside_generation: Row


def reconcile(
    baseline: Billing,
    evidence: Evidence,
    csv: bytes,
    failed_preflight: tuple[Sample, ...],
    known: set[str],
) -> Billing:
    receipt = evidence.receipt
    first, second = evidence.samples
    if (
        len(failed_preflight) != 3
        or receipt.generation_id in known
        or receipt.provider != "Moonshot AI"
        or receipt.key_label != "project-key"
        or receipt.cost_usd <= 0
        or not WINDOW_START <= receipt.created_at <= failed_preflight[0].checked_at
        or failed_preflight[-1].checked_at > first.checked_at
        or (second.checked_at - first.checked_at).total_seconds() < 4
        or any(s.billing != second.billing for s in (*failed_preflight, first))
        or digest(csv) != evidence.activity_csv_sha256
        or _export(csv) != {receipt.generation_id: (receipt.key_label, receipt.cost_usd)}
        or not matched_billing(
            normalized_billing(baseline), normalized_billing(second.billing), receipt.cost_usd
        )
    ):
        raise PackError("The outside-study receipt does not reconcile both preflight counters.")
    return second.billing


def prepare(plan: Plan, cases: dict[str, Case]) -> request169.Recovery:
    recovery = request169.prepare(plan, cases)
    original = _read(request169.PACKET / "proposal.json")
    raw = _read(EVIDENCE)
    evidence = Evidence.model_validate_json(raw)
    counter = _read(COUNTER)
    check = json.loads(counter)
    if (
        digest(original) != ORIGINAL
        or encode(recovery.proposal) != original
        or evidence.original_proposal_sha256 != ORIGINAL
        or evidence.counter_sha256 != digest(counter)
        or check["paid_calls"] != 0
        or check["review_status"] != "review_pending"
    ):
        raise PackError("The launch attribution does not bind the original request 169 proposal.")
    known = recovery.state.seen | set(_export(_read(ROOT / "phase-a-request-169-activity.csv")))
    failed_preflight = tuple(Sample.model_validate_json(json.dumps(s)) for s in check["samples"])
    closing = reconcile(
        recovery.proposal.observed_billing, evidence, _read(CSV), failed_preflight, known
    )
    recovery.proposal = Packet.model_validate(
        {
            **recovery.proposal.model_dump(),
            "observed_billing": closing,
            "attribution_launcher_sha256": digest(_read(Path(__file__))),
            "launch_attribution_sha256": digest(raw),
            "outside_generation": evidence.receipt,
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
            request169._require_approval(args.approved_sha256)
            if request169.TARGET.exists():
                raise PackError("The request 169 continuation already has a local journal.")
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
            raise PackError("The attributed request 169 proposal differs from independent replay.")
        if args.mode in ("prepare", "check"):
            print(f"Verified attributed request 169 proposal {sha}")
            return 0
        if args.mode == "resume":
            request169._require_approval(sha)
            request169._collect(
                plan, cases, recovery, LiveClient(os.environ.get("OPENROUTER_API_KEY", ""))
            )
            recovery = prepare(plan, cases)
        report = request169.verify_segment(plan, cases, recovery)
        path = request169.TARGET / "summary.json"
        if args.mode == "resume":
            with path.open("xb") as out:
                out.write(encode(report))
        elif path.is_file() and _read(path) != encode(report):
            raise PackError("The stored request 169 summary differs from independent replay.")
        print(f"Request 169 segment {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 169 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
