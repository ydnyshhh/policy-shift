"""Attribute the billing gap and continue the exact request 11 prefix."""

import argparse
import csv
import io
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import Literal

from pydantic import AwareDatetime

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _read, _write_tree
from policyshift.m17.journal import Money, _db, _meta
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live.collection import (
    Ending,
    Launch,
    ReplayState,
    Report,
    _drive,
    _read_segment,
    _report,
    _scan,
)
from policyshift.m17_live.continuation import LINK_ROOT, ROOT, Link, prepare
from policyshift.m17_live.preflight import (
    Billing,
    LiveClient,
    Preflight,
    matched_billing,
    preflight,
    verify_preflight,
)
from policyshift.m17_live.request11 import DRAFT_ROOT, JOURNAL_SHA, Draft, build_draft
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study_live.settlement import Generation

CSV = ROOT / "phase-a-request-11-full-activity.csv"
RECEIPTS = ROOT / "phase-a-request-11-activity-receipts.json"
PACKET = ROOT / "phase-a-request-11-attributed"
TARGET = ROOT / "phase-a-from-request-11"


class Row(Contract):
    generation_id: str
    created_at: AwareDatetime
    model: str
    provider: str
    key_label: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Money
    is_byok: Literal[False]


class Evidence(Contract):
    schema_version: Literal["m17-request-11-activity-receipts-1"]
    source: Literal["openrouter_activity_export_and_read_only_generation_receipts"]
    observed_at: AwareDatetime
    csv_sha256: Digest
    receipts: tuple[Row, ...]
    closing_sample: Billing
    paid_calls: Literal[0]


class Attribution(Contract):
    csv_sha256: Digest
    receipts_sha256: Digest
    original_outside_count: int
    later_outside_count: int
    total_outside_count: int
    total_outside_usd: Money
    accounted_increment_usd: Money
    outside_providers: tuple[str, ...]
    last_creation_utc: AwareDatetime


class Packet(Contract):
    schema_version: Literal["m17-request-11-attributed-1"] = "m17-request-11-attributed-1"
    review_status: Literal["review_pending"] = "review_pending"
    launcher_sha256: Digest
    draft_sha256: Digest
    attribution: Attribution
    draft: Draft


class Segment(Contract):
    packet_sha256: Digest
    parent_journal_sha256: Digest
    confirmed_receipt: Generation
    counter: Billing


@dataclass
class Prefix:
    previous: Launch
    link: Link
    state: ReplayState
    receipt: Generation
    packet: Packet


def _export(raw: bytes) -> dict[str, tuple[str, Decimal]]:
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    if reader.fieldnames != ["Generation ID", "API Key", "Value", "% of Total"]:
        raise PackError("Expected the itemized USD Activity export with API key attribution.")
    result = {}
    for row in reader:
        identity = row["Generation ID"]
        cost = Decimal(row["Value"])
        if identity in result or not cost.is_finite() or cost < 0:
            raise PackError("Duplicate generation or invalid USD cost in the Activity export.")
        result[identity] = (row["API Key"], cost)
    return result


def _prefix_count(rows: list[Row], target: Decimal, cutoff: datetime) -> int:
    billed = Decimal(0)
    for i, row in enumerate(rows, 1):
        if row.created_at > cutoff:
            break
        billed += row.cost_usd
        if billed == target:
            return i
        if billed > target:
            break
    raise PackError("An archived counter does not match an exact chronological charge prefix.")


def attribute(
    draft: Draft,
    link: Link,
    receipt: Generation,
    csv_raw: bytes,
    raw: bytes,
    known: set[str],
) -> Attribution:
    evidence = Evidence.model_validate_json(raw)
    rows = sorted(evidence.receipts, key=lambda r: (r.created_at, r.generation_id))
    actual = {row.generation_id: (row.key_label, row.cost_usd) for row in rows}
    anchor = receipt.meter.generation
    if (
        evidence.csv_sha256 != digest(csv_raw)
        or actual != _export(csv_raw)
        or len(actual) != len(rows)
        or set(actual) & known != {anchor}
        or {r.key_label for r in rows} != {"project-key"}
    ):
        raise PackError("The exported generations and independent receipts do not match.")
    for row in rows:
        match = re.fullmatch(r"gen-(\d{10})-[A-Za-z0-9_-]+", row.generation_id)
        if (
            match is None
            or int(row.created_at.timestamp()) != int(match[1])
            or row.created_at < draft.linked_billing_baseline_utc
            or row.created_at > evidence.observed_at
        ):
            raise PackError("An itemized charge falls outside its verified time window.")
    study = next(r for r in rows if r.generation_id == anchor)
    meter = receipt.meter
    if (
        study.model,
        study.provider,
        study.prompt_tokens,
        study.completion_tokens,
        study.cost_usd,
    ) != (receipt.model, receipt.provider, meter.prompt, meter.completion, meter.cost_usd):
        raise PackError("The request 10 receipt is inconsistent with the itemized evidence.")
    other = [r for r in rows if r.generation_id != anchor]
    total = sum((r.cost_usd for r in other), Decimal(0))
    accounted = total + study.cost_usd
    if not matched_billing(link.fresh_billing, evidence.closing_sample, accounted):
        raise PackError("The complete itemized total differs from the current billing counters.")
    return Attribution(
        csv_sha256=evidence.csv_sha256,
        receipts_sha256=digest(raw),
        original_outside_count=_prefix_count(
            other, draft.original_gap.unattributed_usd, draft.original_gap.cutoff_utc
        ),
        later_outside_count=_prefix_count(
            other, draft.latest_gap.unattributed_usd, draft.latest_gap.cutoff_utc
        ),
        total_outside_count=len(other),
        total_outside_usd=total,
        accounted_increment_usd=accounted,
        outside_providers=tuple(sorted({r.provider for r in other})),
        last_creation_utc=rows[-1].created_at,
    )


def prefix(plan: Plan, cases: dict[str, Case]) -> Prefix:
    draft = build_draft(plan, cases)
    draft_raw = _read(DRAFT_ROOT / "draft.json")
    if encode(draft) != draft_raw:
        raise PackError("The archived request 11 draft failed independent verification.")
    retained = prepare(plan, cases)
    sha, meta, rows = _read_segment(LINK_ROOT)
    previous = Launch.model_validate_json(meta["launch"])
    link = Link.model_validate_json(meta["link"])
    state = retained.state
    _scan(plan, cases, previous, rows, state, first_request_sha256=link.first_request_sha256)
    last = state.last
    if sha != JOURNAL_SHA or last is None or last.settlement is None or state.held:
        raise PackError("The linked parent does not preserve its exact settled prefix.")
    receipt = last.settlement.generation
    attributed = attribute(draft, link, receipt, _read(CSV), _read(RECEIPTS), state.seen)
    packet = Packet(
        launcher_sha256=digest(_read(Path(__file__))),
        draft_sha256=digest(draft_raw),
        attribution=attributed,
        draft=draft,
    )
    state.closed = False
    state.last = None
    state.reconciled = state.settled
    return Prefix(previous, link, state, receipt, packet)


def _bind(
    plan: Plan, prior: Prefix, fresh: Preflight, receipt: Generation, billing: Billing
) -> tuple[Launch, Segment]:
    verify_preflight(plan, fresh, prior=prior.state.settled)
    if (
        fresh.source != prior.previous.source
        or receipt != prior.receipt
        or billing != fresh.after
        or not matched_billing(
            prior.link.fresh_billing, billing, prior.packet.attribution.accounted_increment_usd
        )
    ):
        raise CollectionBlocked(
            "Fresh billing, route or receipt is outside the independently attributed window."
        )
    return Launch(
        source=fresh.source,
        preflight=fresh,
        preflight_sha256=digest(encode(fresh)),
        run_id=prior.previous.run_id,
    ), Segment(
        packet_sha256=digest(encode(prior.packet)),
        parent_journal_sha256=JOURNAL_SHA,
        confirmed_receipt=receipt,
        counter=billing,
    )


def verified_segment(plan: Plan, cases: dict[str, Case], prior: Prefix, root: Path) -> Report:
    sha, meta, rows = _read_segment(root)
    if not {"launch", "link"} <= meta.keys() <= {"launch", "link", "end"}:
        raise PackError("The request 11 segment has no verified parent link.")
    run = Launch.model_validate_json(meta["launch"])
    link = Segment.model_validate_json(meta["link"])
    ending = Ending.model_validate_json(meta["end"]) if "end" in meta else None
    if (
        encode(run) != meta["launch"]
        or encode(link) != meta["link"]
        or (ending is not None and encode(ending) != meta["end"])
        or (run, link) != _bind(plan, prior, run.preflight, link.confirmed_receipt, link.counter)
    ):
        raise PackError(
            "The request 11 segment does not match its attributed parent and preflight."
        )
    state = prior.state
    settled_prefix = state.settled
    _scan(
        plan, cases, run, rows, state, first_request_sha256=prior.packet.draft.next_request_sha256
    )
    return _report(plan, run, sha, state, ending, prior=settled_prefix)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "check", "resume", "verify"))
    parser.add_argument("--approved-sha256")
    args = parser.parse_args()
    try:
        plan, cases = load_inputs(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m12-v2/qa-final"),
            Path("configs/experiments/m17-wafer-historical.json"),
        )
        verify_plan(plan, ROOT / "plan")
        prior = prefix(plan, cases)
        raw = encode(prior.packet)
        sha = digest(raw)
        files = {"packet.json": raw, "SHA256SUMS": f"{sha}  packet.json\n".encode()}
        if args.mode == "prepare":
            _write_tree(PACKET, files)
            print(f"Attributed request 11 packet {sha}")
            return 0
        _inventory(PACKET, set(files))
        if any(_read(PACKET / name) != content for name, content in files.items()):
            raise PackError("The attributed packet differs from independent verification.")
        if args.mode == "check":
            print(f"Verified attributed request 11 packet {sha}")
            return 0
        if args.mode == "resume":
            if args.approved_sha256 != sha or TARGET.exists():
                raise CollectionBlocked(
                    "The exact approved packet and a fresh segment are required."
                )
            client = LiveClient(os.environ.get("OPENROUTER_API_KEY", ""))
            live_route = preflight(plan, client, prior=prior.state.settled)
            events = client.lookups(prior.receipt.meter.generation)
            receipt = events[-1].receipt if events else None
            if receipt is None:
                raise CollectionBlocked("Request 10 has no fresh matching receipt.")
            run, link = _bind(plan, prior, live_route, receipt, client.billing())
            if not 0 <= (datetime.now(UTC) - run.preflight.checked_at).total_seconds() <= 120:
                raise CollectionBlocked("Request 11 preflight expired.")
            print(
                "Request 11 preflight passed · "
                f"key headroom USD {link.counter.key_remaining_usd} · "
                f"prepaid headroom USD {link.counter.credit_remaining}",
                flush=True,
            )
            with _db(TARGET, fresh=True) as db:
                _meta(db, run, "launch")
                _meta(db, link, "link")
                end = _drive(
                    db,
                    plan,
                    cases,
                    client,
                    run,
                    prior.state,
                    monotonic,
                    sleep,
                    print,
                    first_request_sha256=prior.packet.draft.next_request_sha256,
                )
                _meta(db, end, "end")
            prior = prefix(plan, cases)
        report = verified_segment(plan, cases, prior, TARGET)
        path = TARGET / "summary.json"
        if args.mode == "resume":
            with path.open("xb") as out:
                out.write(encode(report))
        elif path.is_file() and _read(path) != encode(report):
            raise PackError("The stored request 11 report differs from independent replay.")
        print(f"Request 11 segment {report.ending.reason} · USD {report.settled_usd} settled")
        return 0 if report.ending.reason == "complete" and report.account_reconciled else 2
    except (PackError, OSError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"Request 11 blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
