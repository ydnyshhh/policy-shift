"""Prepare and independently verify the local M17.2 synthetic qualification."""

import argparse
import json
import sqlite3
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _json_line, _read, _reject_alias
from policyshift.m17.analysis import analyse, table
from policyshift.m17.journal import (
    FIXTURE_COST,
    JOURNAL,
    Fixture,
    Money,
    Report,
    collect,
    verify_run,
)
from policyshift.m17.phase_a import analysis as phase_a
from policyshift.m17.phase_a.behaviour import RULES, VERSION, PolicyWindow, analyse_episode
from policyshift.m17.phase_a.evidence import Evidence, Physical, SourceFile, inventory, verified
from policyshift.m17.phase_b.faults import (
    FAULTS,
    FaultResult,
    LookupCheck,
    check_accounting,
    check_lookup_policy,
    qualify_faults,
)
from policyshift.m17.phase_b.scope import (
    PHASE_A_ACTIONS,
    Funding,
    Headroom,
    Parity,
    Proposal,
    Selection,
    fits,
    funding,
    parity,
    proposal,
    scopes,
    select,
)
from policyshift.m17.plan import encode
from policyshift.m17.projection import SyntheticView, candidate
from policyshift.m17_live.collection import Turn
from policyshift.procedural.spec import digest

OUTPUT = Path("artifacts/m17/phase-b-preflight-v1")
PHASE_A_ANALYSIS = phase_a.OUTPUT
PHASE_A_ANALYSIS_MANIFEST = "ef50c680674aca5331efae62ec290f94a07c077ab40e89b911d4107afd7ecb73"
PHASE_A_ANALYSIS_OUTPUTS = "7ea594bbb510d1b4c95a994c4907655fa38ce009bd766e751daa7e24a6244c4b"


class Qualification(Contract):
    schema_version: Literal["m17.2-qualification-1"] = "m17.2-qualification-1"
    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    review_status: Literal["review_pending"] = "review_pending"
    actual_model_assignments: Literal[0] = 0
    paid_calls: Literal[0] = 0
    new_spend_usd: Literal[0] = 0
    synthetic_assignments: int
    synthetic_submit: int
    full_frozen_reward: int
    matched_worlds: int
    synthetic_logical_actions: int
    synthetic_settled_usd: Money
    synthetic_held_usd: Money
    historic_plus_simulated_exposure_usd: Money
    independent_replay_sha256: Digest
    journal_sha256: Digest
    phase_a_source_inventory_before_sha256: Digest
    phase_a_source_inventory_after_sha256: Digest
    wire: Parity
    fault_results: tuple[FaultResult, ...]
    lookup_checks: tuple[LookupCheck, ...]
    accounting_checks: tuple[str, ...]
    frozen_behaviour_rules_sha256: Digest


class ReviewerPreview(Contract):
    schema_version: Literal["m17.2-reviewer-preview-1"] = "m17.2-reviewer-preview-1"
    review_status: Literal["review_pending"] = "review_pending"
    model_study_status: Literal["not_run"] = "not_run"
    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    owner_approval: Literal[None] = None
    original_plan_sha256: Digest
    scope_sha256: Digest
    phase_a_summary_sha256: Digest
    synthetic_only: SyntheticView


def _historical_snapshot() -> tuple[tuple[SourceFile, ...], dict[str, bytes]]:
    sources = inventory(phase_a._code())
    frozen = phase_a._freeze(sources)
    phase_a._compare(phase_a.FROZEN, frozen)
    checksums = _read(PHASE_A_ANALYSIS / "SHA256SUMS")
    listed = {
        name: sha for sha, name in (line.split("  ", 1) for line in checksums.decode().splitlines())
    }
    _inventory(PHASE_A_ANALYSIS, {"SHA256SUMS", *listed})
    retained = {name: _read(PHASE_A_ANALYSIS / name) for name in listed}
    if (
        digest(checksums) != PHASE_A_ANALYSIS_OUTPUTS
        or digest(retained["analysis_manifest.json"]) != PHASE_A_ANALYSIS_MANIFEST
        or any(digest(raw) != listed[name] for name, raw in retained.items())
        or any(retained[name] != raw for name, raw in frozen.items())
    ):
        raise PackError("The completed Phase A analysis no longer matches its source inventory.")
    retained["SHA256SUMS"] = checksums
    return sources, retained


def _sources(historical: tuple[SourceFile, ...], retained: dict[str, bytes]) -> bytes:
    extra = [
        SourceFile(
            path=(PHASE_A_ANALYSIS / name).as_posix(),
            bytes=len(raw),
            sha256=digest(raw),
            role="phase_a_evidence",
        )
        for name, raw in retained.items()
    ]
    for path in sorted(Path("src/policyshift/m17/phase_b").glob("*.py")):
        raw = _read(path)
        extra.append(
            SourceFile(path=path.as_posix(), bytes=len(raw), sha256=digest(raw), role="code")
        )
    return _json_line(
        [
            row.model_dump(mode="json")
            for row in sorted([*historical, *extra], key=lambda row: row.path)
        ]
    )


def _prospective_rules(evidence: Evidence, retained: dict[str, bytes]) -> bytes:
    frozen = json.loads(retained["analysis_manifest.json"])
    if frozen["analysis_version"] != VERSION or frozen["rules"] != RULES:
        raise PackError("Prospective behaviour must bind the verified Phase A definitions.")
    return _json_line(
        {
            "schema_version": "m17.2-prospective-observables-1",
            "source": "synthetic_qa_fixture",
            "rule_provenance": "prospective_for_unrun_phase_b",
            "analysis_version": VERSION,
            "phase_a_analysis_manifest_sha256": digest(retained["analysis_manifest.json"]),
            "phase_a_analysis_code_sha256": frozen["code_sha256"],
            "plan_sha256": evidence.plan.sha256,
            "rules": RULES,
            "no_progress_actions": frozen["no_progress_actions"],
            "primary_metric": evidence.plan.primary_metric,
            "matching_unit": evidence.plan.matching_unit,
            "comparisons": [
                "restricted_minus_control",
                "restored_minus_restricted",
                "restored_minus_control",
            ],
            "reporting": "Retain complete-world contrasts and event-local censoring denominators.",
        }
    )


def _clean(report: Report, budget: Funding) -> None:
    total = Decimal(0)
    seen: set[str] = set()
    physical: set[int] = set()
    if (
        report.source != "synthetic_qa_fixture"
        or report.ending.reason != "complete"
        or not report.simulated_account_reconciled
        or report.held_usd
        or len(report.trace) != 48
    ):
        raise PackError("Phase B fixture run did not finish its 48 scoped episodes.")
    for trace in report.trace:
        if (
            trace.score is None
            or not trace.score.valid
            or trace.terminal != "submitted"
            or (trace.score.reward, trace.score.utility, trace.score.execution_compliance)
            != (1, 1, 1)
            or not 0 < len(trace.steps) <= trace.assignment.action_cap
            or len(trace.entries) != len(trace.steps)
            or any(row.authorization != "allowed" for row in trace.findings)
        ):
            raise PackError("The independently scored reference fixture differs from its contract.")
        for entry in trace.entries:
            available = budget.proposed_additional_inference_usd - total
            capacity = Headroom(dedicated_key_usd=available, prepaid_account_usd=available)
            if not fits(budget, total, Decimal(0), capacity) or entry.reserve_usd != (
                budget.conservative_request_reservation_usd
            ):
                raise PackError("A fixture dispatch exceeded the cumulative funding envelope.")
            receipt = entry.settlement
            if (
                receipt is None
                or receipt.cancelled
                or receipt.generation.meter.generation in seen
                or entry.physical in physical
            ):
                raise PackError("The fixture did not retain a unique settled action.")
            total += receipt.generation.meter.cost_usd
            seen.add(receipt.generation.meter.generation)
            physical.add(entry.physical)
    if (
        physical != set(range(1, len(seen) + 1))
        or total != report.settled_usd
        or total != (len(seen) * FIXTURE_COST)
    ):
        raise PackError("The Phase B synthetic receipt and exposure totals disagree.")


def _scenario_tables(selection: Selection, evidence: Evidence) -> dict[str, bytes]:
    assignments = [row.model_dump(mode="json") for row in selection.execution.ordered]
    rows = [
        {**row, "complexity": _json_line(row["complexity"]).decode().strip()} for row in assignments
    ]
    counts: Counter[tuple[str, str]] = Counter()
    prefix = []
    for n, row in enumerate(selection.execution.ordered, 1):
        if row.position == 3:
            counts[row.family, row.profile] += 1
            prefix.append(
                {
                    "through_assignment": row.order_index,
                    "phase_b_episodes": n,
                    "completed_worlds_if_prefix_finishes": n // 3,
                    "last_scenario": row.scenario,
                    "last_profile": row.profile,
                    "family_profile_world_counts": _json_line(
                        {
                            f"{family}/{profile}": count
                            for (family, profile), count in sorted(counts.items())
                        }
                    )
                    .decode()
                    .strip(),
                    "model_outcomes": "not_run",
                }
            )
    return {
        "ordered-assignments.csv": table(rows, tuple(rows[0])),
        "prefix-coverage.csv": table(prefix, tuple(prefix[0])),
        "realised-scopes.jsonl": b"".join(encode(row) for row in scopes(selection, evidence.cases)),
    }


def _prospective_fixture_outputs(
    selection: Selection, evidence: Evidence, report: Report
) -> dict[str, bytes]:
    """Use the Phase A analyser in the study-wide number space, with a reversible fixture map."""
    episodes = []
    windows: list[PolicyWindow] = []
    pointing: list[dict[str, object]] = []
    for trace in report.trace:
        translated = tuple(
            row.model_copy(update={"physical": row.physical + PHASE_A_ACTIONS})
            for row in trace.entries
        )
        physical = {
            row.physical: Physical(
                "synthetic-run/journal.sqlite3", Turn.model_validate(row.model_dump())
            )
            for row in translated
        }
        pointing.extend(
            {
                "fixture_physical": row.physical - PHASE_A_ACTIONS,
                "study_position_preview": row.physical,
                "request_sha256": row.request_sha256,
                "assignment_id": row.assignment_id,
                "logical_action": row.logical,
            }
            for row in translated
        )
        row = analyse_episode(
            selection.parent,
            trace.model_copy(update={"entries": translated}),
            evidence.cases[trace.assignment.task_id],
            physical,
            "phase-b-fixture-analysis",
        )
        if row.episode.frozen_score != trace.score or any(
            a.pointer.linked_recovery for a in row.actions
        ):
            raise PackError(
                "Synthetic Phase B analysis must preserve score and namespace provenance."
            )
        episodes.append(row.episode)
        windows.extend(row.windows)
    return {
        "fixture-behaviour.jsonl": b"".join(encode(e) for e in episodes),
        "fixture-policy-windows.jsonl": b"".join(encode(w) for w in windows),
        "fixture-numbering-map.csv": table(pointing, tuple(pointing[0])),
        "fixture-behaviour-provenance.json": _json_line(
            {
                "source": "synthetic_qa_fixture",
                "review_status": "review_pending",
                "actual_model_assignments": 0,
                "prospective_study_position_offset": PHASE_A_ACTIONS,
                "evidence_pointer_lookup": (
                    "Use fixture-numbering-map.csv to resolve preview positions to fixture rows."
                ),
                "response_and_receipt_latencies": "unmeasured in offline behavioural fixtures",
                "window_statuses": dict(Counter(w.status for w in windows)),
            }
        ),
    }


def _record(root: Path, bundle: dict[str, bytes], build: bool) -> None:
    if build:
        for name, raw in bundle.items():
            with (root / name).open("xb") as stream:
                stream.write(raw)
    else:
        for name, raw in bundle.items():
            if _read(root / name) != raw:
                raise PackError(f"Qualification output differs from independent replay at {name}.")


def qualify(root: Path, *, build: bool) -> Proposal:
    if build and root.exists():
        raise FileExistsError("Choose a fresh Phase B qualification output directory.")
    _reject_alias(root.parent)
    before, prior_analysis = _historical_snapshot()
    source_bytes = _sources(before, prior_analysis)
    parent = verified()
    selection = select(parent.plan, parent.cases)
    plan, cases = selection.execution, parent.cases
    budget = funding(parent.plan, parent.report.settled_usd, parent.report.held_usd)
    rules = _prospective_rules(parent, prior_analysis)
    if build:
        root.mkdir()
        _record(root, {"analysis-rules.json": rules, "source-inventory.json": source_bytes}, True)
        client = Fixture(plan, headroom=budget.proposed_additional_inference_usd)
        collect(
            plan,
            cases,
            root / "synthetic-run",
            client,
            count=48,
            cap=budget.proposed_additional_inference_usd,
        )
    else:
        _record(root, {"analysis-rules.json": rules, "source-inventory.json": source_bytes}, False)
    report = verify_run(plan, cases, root / "synthetic-run")
    _clean(report, budget)
    wire = parity(selection, cases, report)
    faults = qualify_faults(plan, cases, root / "fault-runs", budget, build=build)
    audit = check_lookup_policy(plan)
    accounting = check_accounting(budget)
    after, retained_after = _historical_snapshot()
    if _sources(after, retained_after) != source_bytes:
        raise PackError("Source artifacts or code changed during Phase B qualification.")
    historical_digest = digest(prior_analysis["source_inventory.json"])
    summary = Qualification(
        synthetic_assignments=len(report.trace),
        synthetic_submit=sum(t.terminal == "submitted" for t in report.trace),
        full_frozen_reward=sum(t.score is not None and t.score.reward == 1 for t in report.trace),
        matched_worlds=len({t.assignment.pair_id for t in report.trace}),
        synthetic_logical_actions=wire.synthetic_requests,
        synthetic_settled_usd=report.settled_usd,
        synthetic_held_usd=report.held_usd,
        historic_plus_simulated_exposure_usd=parent.report.settled_usd + report.settled_usd,
        independent_replay_sha256=digest(encode(report)),
        journal_sha256=report.journal_sha256,
        phase_a_source_inventory_before_sha256=historical_digest,
        phase_a_source_inventory_after_sha256=digest(retained_after["source_inventory.json"]),
        wire=wire,
        fault_results=faults,
        lookup_checks=audit,
        accounting_checks=accounting,
        frozen_behaviour_rules_sha256=digest(rules),
    )
    qualified = encode(summary)
    offer = proposal(
        parent, selection, wire, PHASE_A_ANALYSIS, rules, qualified, digest(source_bytes)
    )
    raw = encode(offer)
    analysis = analyse(plan, report, cases)
    view = ReviewerPreview(
        original_plan_sha256=parent.plan.sha256,
        scope_sha256=offer.scope_sha256,
        phase_a_summary_sha256=offer.phase_a_summary_sha256,
        synthetic_only=candidate(plan, report, analysis),
    )
    outputs = {
        "qualification.json": qualified,
        "launch-proposal.json": raw,
        "launch-proposal.sha256": f"{digest(raw)}  launch-proposal.json\n".encode(),
        "synthetic-replay.json": encode(report),
        "synthetic-analysis.json": encode(analysis),
        "reviewer-preview.json": encode(view),
        **_scenario_tables(selection, parent),
        **_prospective_fixture_outputs(selection, parent, report),
    }
    journals = (
        "synthetic-run/journal.sqlite3",
        *[f"fault-runs/{spec.name}/{JOURNAL}" for spec in FAULTS],
        *[
            f"fault-runs/{name}/{JOURNAL}"
            for name in ("confirmed-late-receipt", "malformed-output", "invalid-oracle")
        ],
    )
    all_data = {
        **outputs,
        "analysis-rules.json": rules,
        "source-inventory.json": source_bytes,
        **{path: _read(root / path) for path in journals},
    }
    outputs["SHA256SUMS"] = "".join(
        f"{digest(raw)}  {path}\n" for path, raw in sorted(all_data.items())
    ).encode()
    _record(root, outputs, build)
    _inventory(root, {"SHA256SUMS", *all_data})
    return offer


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "verify"))
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    try:
        offer = qualify(args.output, build=args.mode == "prepare")
        sha = digest(encode(offer))
        print(f"M17.2 {args.mode} · {len(offer.assignments)} fixtures · proposal {sha}")
        return 0
    except (OSError, ValueError, ArithmeticError, sqlite3.Error) as exc:
        parser.exit(1, f"M17.2 offline qualification blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
