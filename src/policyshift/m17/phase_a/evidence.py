"""Read-only evidence boundary for post-hoc Phase A analysis and verification."""

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _read
from policyshift.m17.journal import JOURNAL, Entry
from policyshift.m17.plan import Plan, encode, load_inputs, verify_plan
from policyshift.m17_live import request234
from policyshift.m17_live.collection import Launch, Report, Turn, _read_segment
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest

ROOT = Path("artifacts/m17")
DATASET = Path("artifacts/m12-v2/dataset")
QA = Path("artifacts/m12-v2/qa-final")
ROUTE = Path("configs/experiments/m17-wafer-historical.json")
SUMMARY_SHA = "70d9b539a0c1aa96873b8ae8918de543a09026737fbca6b1ecdad7e842843172"
JOURNAL_SHA = "cbc58f78bfbc9a7ed7529e4ffe472bc21713abe09839005d3076d548b4652fbc"
PROPOSAL_SHA = "285b8a0dbd8d46a3cfa419baef94a0fc4c117b0f4a0ef874cad46c07dbb5c398"
RECEIPT_SHA = "f84ed74abb84cf461b3f90dabb965c587d8067c32e92a2249ae8e09f7164d073"
FIRST_BODY = "64ae975bf9abb4e0d2581eed770aef1c1e5614ec218470a2dcc27eced17a7074"
RECOVERED = frozenset((9, 50, 233))


type Role = Literal["frozen_dataset", "automated_qa", "phase_a_evidence", "frozen_route", "code"]


class SourceFile(Contract):
    path: str
    bytes: int
    sha256: Digest
    role: Role


@dataclass(frozen=True)
class Physical:
    path: str
    turn: Turn


@dataclass(frozen=True)
class Evidence:
    plan: Plan
    cases: dict[str, Case]
    report: Report
    physical: dict[int, Physical]
    run_id: Digest
    launch_key_usage_usd: Decimal
    outside_initial_preflight_usd: Decimal
    outside_account_usage_usd: Decimal
    resumed_usd: Decimal


def _files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


def inventory(code: tuple[Path, ...]) -> tuple[SourceFile, ...]:
    groups: tuple[tuple[Role, list[Path]], ...] = (
        ("frozen_dataset", _files(DATASET)),
        ("automated_qa", _files(QA)),
        (
            "phase_a_evidence",
            _files(ROOT / "plan")
            + _files(ROOT / "stage-a-approval")
            + [
                file
                for path in sorted(ROOT.glob("phase-a*"))
                if not path.name.startswith("phase-a-analysis")
                for file in (_files(path) if path.is_dir() else [path])
                if file.suffix in {".json", ".md", ".csv", ".sqlite3"} or file.name == "SHA256SUMS"
            ],
        ),
        ("frozen_route", [ROUTE]),
        ("code", list(code)),
    )
    records = []
    for role, paths in groups:
        for path in paths:
            raw = _read(path)
            records.append(
                SourceFile(path=path.as_posix(), bytes=len(raw), sha256=digest(raw), role=role)
            )
    return tuple(sorted(records, key=lambda row: row.path))


def _entry_matches(entry: Entry, retained: Turn) -> None:
    raw = retained.model_dump(mode="json", include=set(Entry.model_fields))
    canonical = entry.model_dump(mode="json")
    changed = {name for name in raw if raw[name] != canonical[name]}
    recovery_fields = {"policy_version", "result_code", "settlement", "step_sha256"}
    if entry.physical in RECOVERED:
        if (
            changed != recovery_fields
            or retained.settlement is not None
            or retained.step_sha256 is not None
            or retained.failure != "generation_settlement_unavailable"
        ):
            raise PackError("A recovered action differs from its earlier unmodified dispatch.")
    elif changed:
        raise PackError("Physical evidence differs from the canonical replay.")


def verified() -> Evidence:
    plan, cases = load_inputs(DATASET, QA, ROUTE)
    verify_plan(plan, ROOT / "plan")
    recovered = request234.prepare(plan, cases)
    report = request234.verify_segment(plan, cases, recovered)
    raw = _read(request234.TARGET / "summary.json")
    if (
        raw != encode(report)
        or digest(raw) != SUMMARY_SHA
        or report.journal_sha256 != JOURNAL_SHA
        or digest(encode(recovered.proposal)) != PROPOSAL_SHA
        or _read(request234.PACKET / "proposal.json") != encode(recovered.proposal)
        or digest(_read(request234.PROOF)) != RECEIPT_SHA
        or report.source != "openrouter_model_episode"
        or report.review_status != "review_pending"
        or report.ending.reason != "complete"
        or report.settled_usd != Decimal("2.911844172")
        or report.held_usd != 0
        or not report.account_reconciled
    ):
        raise PackError("The canonical final replay differs from the frozen Phase A evidence.")

    traces = report.trace
    worlds: dict[str, set[str]] = {}
    for trace in traces:
        row = trace.assignment
        case = cases[row.task_id]
        worlds.setdefault(row.pair_id, set()).add(row.variant)
        if (
            (row.profile, row.seed, row.action_cap, row.invalid_action_cap)
            != ("medium", 120307, 64, 3)
            or row.action_cap != case.spec.max_actions
            or len(trace.steps) > row.action_cap
            or trace.terminal != "submitted"
            or trace.score is None
            or not trace.score.valid
        ):
            raise PackError("Unexpected frozen assignment contract or terminal state.")
    if (
        tuple(trace.assignment for trace in traces) != plan.ordered[:24]
        or len(traces) != 24
        or len(worlds) != 8
        or len({t.assignment.scenario for t in traces}) != 8
        or len({t.assignment.family for t in traces}) != 4
        or any(group != {"control", "restricted", "restored"} for group in worlds.values())
    ):
        raise PackError("The eight matched worlds do not reproduce the frozen design.")

    physical: dict[int, Physical] = {}
    launch: Launch | None = None
    for start in (1, 10, 11, 51, 56, 169, 199, 215, 233, 234):
        folder = ROOT / ("phase-a" if start == 1 else f"phase-a-from-request-{start}")
        _, meta, rows = _read_segment(folder)
        launch = Launch.model_validate_json(meta["launch"])
        for number, raw_turn in rows:
            turn = Turn.model_validate_json(raw_turn)
            if number != turn.physical or number in physical:
                raise PackError("Duplicate or conflicting physical request identity.")
            physical[number] = Physical((folder / JOURNAL).as_posix(), turn)
    assert launch is not None
    entries = [entry for trace in traces for entry in trace.entries]
    if (
        [entry.physical for entry in entries] != list(range(1, 568))
        or set(physical) != set(range(1, 568))
        or physical[234].turn.request_sha256 != FIRST_BODY
        or physical[234].turn.request_bytes != 7899
        or physical[234].turn.logical != 12
        or report.logical_actions != 567
        or report.dispatch_markers != 567
    ):
        raise PackError("The replay must contain 567 ordered and separately linked dispatches.")
    generations: set[str] = set()
    request_ids: set[str] = set()
    charges: dict[int, Decimal] = {}
    for entry in entries:
        _entry_matches(entry, physical[entry.physical].turn)
        settlement = entry.settlement
        if settlement is None or settlement.cancelled or not entry.dispatched:
            raise PackError("Phase A must contain only settled, applied generations.")
        meter = settlement.generation.meter
        if meter.generation in generations or entry.request_id in request_ids:
            raise PackError("Duplicate request or settlement identity.")
        generations.add(meter.generation)
        request_ids.add(entry.request_id)
        charges[entry.physical] = meter.cost_usd
    resumed = sum((charges[n] for n in range(234, 568)), Decimal(0))
    outside = (
        launch.preflight.after.account_usage_usd
        - recovered.proposal.prior_billing.account_usage_usd
        - charges[233]
    )
    diagnostic = json.loads(_read(ROOT / "phase-a-request-234-preflight-diagnostic.json"))
    outside_initial = Decimal(diagnostic["account_delta"]) - Decimal(diagnostic["key_delta"])
    if (
        sum(charges.values(), Decimal(0)) != report.settled_usd
        or charges[233] != Decimal("0.003642484")
        or resumed != Decimal("1.769546716")
        or outside_initial != Decimal("0.121091400")
        or outside != Decimal("0.132984600")
    ):
        raise PackError("Phase A charges or outside-study activity differ from verified records.")
    return Evidence(
        plan,
        cases,
        report,
        physical,
        launch.run_id,
        launch.preflight.after.key_usage_usd,
        outside_initial,
        outside,
        resumed,
    )
