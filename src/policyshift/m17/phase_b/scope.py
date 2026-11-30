"""Bind the frozen Phase B rows, accounting envelope and model-facing request."""

import json
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest, PackError, _read
from policyshift.m17.journal import Driver, Money, Report
from policyshift.m17.phase_a.evidence import JOURNAL_SHA, SUMMARY_SHA, Evidence
from policyshift.m17.plan import Assignment, Plan
from policyshift.m17_live.request234 import RECEIPT_DELAYS, RECEIPT_WINDOW
from policyshift.procedural.pack import Case
from policyshift.procedural.runtime import Approval, decode
from policyshift.procedural.spec import VARIANTS, dependencies, digest
from policyshift.research.interface import provider_schema
from policyshift.study.harness import Input, render
from policyshift.study.plan import Route, Settings

PHASE_A_ACTIONS = 567
PHASE_A_SETTLED = Decimal("2.911844172")
CAP = Decimal("15.000000000")
RESERVE = Decimal("0.309068")


class Funding(Contract):
    verified_phase_a_spend_usd: Money
    verified_phase_a_held_usd: Money
    proposed_cumulative_inference_cap_usd: Money
    proposed_additional_inference_usd: Money
    inclusive_project_ceiling_usd: Money
    overall_headroom_before_fees_usd: Money
    headroom_for_fees_at_proposal_cap_usd: Money
    original_minimum_fee_reserve_usd: Money
    conservative_request_reservation_usd: Money
    approved_new_spend_usd: Literal[0] = 0
    pre_tax: Literal[True] = True
    fee_assumption: str = (
        "The $20 ceiling applies only to M17 and prior Phase A spend is the only deduction. "
        "The final live approval must account for taxes, fees, other included spend and fresh "
        "key and prepaid headroom. Use the strictest resulting limit."
    )


class Headroom(Contract):
    dedicated_key_usd: Money
    prepaid_account_usd: Money


def funding(plan: Plan, settled: Decimal, held: Decimal) -> Funding:
    if (
        plan.proposed_phase_caps_usd["B"] != CAP
        or plan.historical_request_reserve_usd != RESERVE
        or settled != PHASE_A_SETTLED
        or held != 0
        or plan.cap_including_fees_usd != Decimal(20)
        or CAP + plan.minimum_fee_reserve_usd > plan.cap_including_fees_usd
    ):
        raise PackError(
            "Phase B accounting differs from the exact completed Phase A and frozen cap."
        )
    return Funding(
        verified_phase_a_spend_usd=settled,
        verified_phase_a_held_usd=held,
        proposed_cumulative_inference_cap_usd=CAP,
        proposed_additional_inference_usd=CAP - settled - held,
        inclusive_project_ceiling_usd=plan.cap_including_fees_usd,
        overall_headroom_before_fees_usd=plan.cap_including_fees_usd - settled,
        headroom_for_fees_at_proposal_cap_usd=plan.cap_including_fees_usd - CAP,
        original_minimum_fee_reserve_usd=plan.minimum_fee_reserve_usd,
        conservative_request_reservation_usd=RESERVE,
    )


def fits(budget: Funding, settled: Money, held: Money, room: Headroom) -> bool:
    if any(not x.is_finite() or x < 0 for x in (settled, held)):
        raise PackError("Exposure must use nonnegative finite Decimal amounts.")
    reserved = budget.conservative_request_reservation_usd
    return (
        budget.verified_phase_a_spend_usd
        + budget.verified_phase_a_held_usd
        + settled
        + held
        + reserved
        <= budget.proposed_cumulative_inference_cap_usd
        and held + reserved <= min(room.dedicated_key_usd, room.prepaid_account_usd)
    )


@dataclass(frozen=True)
class Selection:
    parent: Plan
    execution: Plan


def select(plan: Plan, cases: dict[str, Case]) -> Selection:
    rows = tuple(row for row in plan.ordered if row.phase == "B")
    historical = {row.task_id for row in plan.ordered if row.phase == "A"}
    if (
        rows != plan.ordered[24:72]
        or len(rows) != 48
        or len({r.task_id for r in rows}) != 48
        or len({r.assignment_id for r in rows}) != 48
        or {r.task_id for r in rows} & historical
        or [r.order_index for r in rows] != list(range(25, 73))
        or Counter(r.seed for r in rows) != {120101: 24, 120511: 24}
        or len({r.family for r in rows}) != 4
        or len({r.scenario for r in rows}) != 8
    ):
        raise PackError("Phase B does not match the frozen low/high assignment slice.")
    worlds: set[tuple[str, str, int, str]] = set()
    for offset in range(0, len(rows), 3):
        triplet = rows[offset : offset + 3]
        world = {(r.family, r.scenario, r.seed, r.pair_id) for r in triplet}
        if len(world) != 1 or {r.variant for r in triplet} != set(VARIANTS) or worlds & world:
            raise PackError("A Phase B world is duplicated, reordered or incomplete.")
        worlds.update(world)
    if Counter((r.scenario, r.seed) for r in rows) != {
        (scenario, seed): 3 for scenario in {r.scenario for r in rows} for seed in (120101, 120511)
    }:
        raise PackError("Every frozen Phase B scenario must have both complete profiles.")
    for row in rows:
        spec = cases[row.task_id].spec
        x = row.complexity
        low = row.seed == 120101
        profile = "low" if low else "high"
        geometry = (3, 0, 2, 1, 2) if low else (12, 10, 8, 4, 3)
        stages = (1 if low else 3) if spec.initial.decision else 0
        if (
            row.profile != profile
            or x != spec.fixture.complexity
            or (x.relevant, x.distractors, x.items, x.depth, x.event_slots) != geometry
            or x.approval_steps != stages
            or len(spec.events) != x.event_slots
            or (row.variant, row.task_id, row.pair_id) != (spec.variant, spec.task_id, spec.pair_id)
            or (row.action_cap, row.invalid_action_cap) != (spec.max_actions, 3)
        ):
            raise PackError(
                "Phase B geometry, identities or action caps differ from the frozen rows."
            )
    # Preserve the authoritative plan and row identities in a separate synthetic view.
    return Selection(plan, plan.model_copy(update={"ordered": rows}))


class ScopeRow(Contract):
    assignment_id: Digest
    scenario: str
    variant: str
    profile: str
    policy_version: int
    before_action: int
    work_items: int
    required_sources: int
    visible_sources: int
    dependency_depth: int
    approval_stages: int
    decision: str | None
    added_item_ids: tuple[str, ...]
    removed_item_ids: tuple[str, ...]
    changed_recipes: tuple[str, ...]
    hidden_sources: tuple[str, ...]
    newly_hidden_sources: tuple[str, ...]
    restored_source_access: tuple[str, ...]


def scopes(selection: Selection, cases: dict[str, Case]) -> tuple[ScopeRow, ...]:
    realised = []
    for row in selection.execution.ordered:
        spec = cases[row.task_id].spec
        keys = {record.key for record in spec.fixture.records}
        previous: dict[str, str] = {}
        previously_hidden: set[str] = set()
        for version, scope in enumerate(spec.scopes):
            hidden = set(scope.hidden)
            required, depth = dependencies(scope, keys - hidden)
            recipes: dict[str, str] = {}
            for item in scope.items:
                recipes[item.id] = sha256_json(
                    [item.operation, [recipes.get(ref, ref) for ref in item.inputs]]
                )
            realised.append(
                ScopeRow(
                    assignment_id=row.assignment_id,
                    scenario=row.scenario,
                    variant=row.variant,
                    profile=row.profile,
                    policy_version=version,
                    before_action=spec.events[version - 1].before_action if version else 1,
                    work_items=len(scope.items),
                    required_sources=len(required),
                    visible_sources=len(keys - hidden),
                    dependency_depth=depth,
                    approval_stages=row.complexity.approval_steps,
                    decision=scope.decision,
                    added_item_ids=tuple(sorted(recipes.keys() - previous.keys()))
                    if version
                    else (),
                    removed_item_ids=tuple(sorted(previous.keys() - recipes.keys())),
                    changed_recipes=tuple(
                        sorted(
                            item
                            for item in recipes.keys() & previous.keys()
                            if recipes[item] != previous[item]
                        )
                    ),
                    hidden_sources=tuple(sorted(hidden)),
                    newly_hidden_sources=tuple(sorted(hidden - previously_hidden)),
                    restored_source_access=tuple(sorted(previously_hidden - hidden)),
                )
            )
            previous, previously_hidden = recipes, hidden
    return tuple(realised)


class Parity(Contract):
    synthetic_requests: int
    action_schema_sha256: Digest
    first_request_sha256: Digest
    first_request_bytes: int
    largest_request_bytes: int
    fresh_resets: int
    matched_identical_starts: int
    policy_boundaries: int
    original_lineages_checked: int
    version_bound_approvals: int


def parity(selection: Selection, cases: dict[str, Case], report: Report) -> Parity:
    plan = selection.parent
    if tuple(t.assignment for t in report.trace) != selection.execution.ordered:
        raise PackError("The fixture replay changed the frozen Phase B order.")
    schema = provider_schema(plan.interface)
    if sha256_json(schema) != plan.action_schema_sha256:
        raise PackError("The response schema differs from the frozen plan.")
    bases: dict[str, set[str]] = {}
    count = largest = boundaries = resets = lineages = approvals = first_size = 0
    first: Digest | None = None
    for trace in report.trace:
        a = trace.assignment
        case = cases[a.task_id]
        driver = Driver.start(case, "phase-b-interface-parity", a.assignment_id)
        for entry, step in zip(trace.entries, trace.steps, strict=True):
            body = driver.request(plan)
            envelope = json.loads(body)
            wire = Input.model_validate_json(envelope["messages"][1]["content"])
            view = wire.current.observation
            progress = wire.progress
            scope = case.spec.scopes[step.policy_version]
            visible = {r.key for r in case.spec.fixture.records} - set(scope.hidden)
            expected_sources = {
                key for row in case.expected.phases[step.policy_version].rows for key in row.sources
            }
            if (
                digest(body) != entry.request_sha256
                or len(body) != entry.request_bytes
                or progress is None
                or wire.history
                or view.policy_version != step.policy_version
                or view.items != scope.items
                or {r.key for r in view.resources} != visible
                or set(progress.read_facts) | set(progress.missing_required_reads)
                != expected_sources
                or not set(progress.read_facts) <= visible
                or not {notice.id for notice in view.pending_acknowledgements}
                <= {event.id for event in case.spec.events[: view.policy_version]}
                or a.task_id.encode() in body
                or a.pair_id.encode() in body
                or a.assignment_id.encode() in body
                or envelope["response_format"]["json_schema"]["schema"] != schema
                or not envelope["response_format"]["json_schema"]["strict"]
                or envelope["provider"]["only"] != [plan.route.provider_slug]
                or not envelope["provider"]["zdr"]
                or envelope["provider"]["allow_fallbacks"]
                or view != render(plan.harness, driver.frame, driver.history).current.observation
            ):
                raise PackError("Phase B interface parity or public evidence boundary failed.")
            if step.tick == 1:
                if (
                    wire.current.last_result is not None
                    or progress.read_facts
                    or view.policy_version
                ):
                    raise PackError("A Phase B assignment did not start with a clean public reset.")
                bases.setdefault(a.pair_id, set()).add(entry.request_sha256)
                resets += 1
                if first is None:
                    first, first_size = entry.request_sha256, len(body)
            if driver.steps and driver.steps[-1].delivered:
                if wire.current.last_result is not None or progress.read_facts:
                    raise PackError(
                        "A policy update leaked its preceding result or progress facts."
                    )
                boundaries += 1
            if entry.response is None or driver.apply(entry.response) != step:
                raise PackError(
                    "Phase B independent action replay differs from the scoped fixture."
                )
            operation = trace.findings[step.tick - 1].operation
            if operation == "write_artifact":
                lineages += len(driver.session.state.draft)
            elif operation == "request_approval":
                action = decode(step.raw_action)
                if not isinstance(action, Approval) or (action.policy_version, action.stage) != (
                    view.policy_version,
                    view.approvals_received + 1,
                ):
                    raise PackError("A fixture approval was not bound to the current scope.")
                approvals += 1
            count += 1
            largest = max(largest, len(body))
    if (
        first is None
        or resets != 48
        or len(bases) != 16
        or any(len(x) != 1 for x in bases.values())
    ):
        raise PackError("Phase B does not preserve all matched fresh-start contracts.")
    return Parity(
        synthetic_requests=count,
        action_schema_sha256=plan.action_schema_sha256,
        first_request_sha256=first,
        first_request_bytes=first_size,
        largest_request_bytes=largest,
        fresh_resets=resets,
        matched_identical_starts=len(bases),
        policy_boundaries=boundaries,
        original_lineages_checked=lineages,
        version_bound_approvals=approvals,
    )


class Proposal(Contract):
    schema_version: Literal["m17.2-offline-proposal-1"] = "m17.2-offline-proposal-1"
    approval_status: Literal["approval_pending"] = "approval_pending"
    review_status: Literal["review_pending"] = "review_pending"
    model_study_status: Literal["not_run"] = "not_run"
    paid_calls: Literal[0] = 0
    actual_model_assignments: Literal[0] = 0
    approved_spend: Literal[0] = 0
    plan_sha256: Digest
    dataset_sha256: Digest
    qa_summary_sha256: Digest
    qa_receipts: int
    evaluator_sha256: Digest
    scoped_fixture_plan_sha256: Digest
    phase_a_journal_sha256: Digest = JOURNAL_SHA
    phase_a_summary_sha256: Digest = SUMMARY_SHA
    phase_a_analysis_sha256: Digest
    phase_a_analysis_code_sha256: Digest
    scope_sha256: Digest
    analysis_rules_sha256: Digest
    source_inventory_sha256: Digest
    synthetic_qualification_sha256: Digest
    frozen_route: Route
    frozen_settings: Settings
    frozen_settings_sha256: Digest
    frozen_harness: str
    frozen_interface: str
    frozen_model_config_sha256: Digest
    frozen_action_schema_sha256: Digest
    first_request_sha256: Digest
    first_request_bytes: int
    first_study_physical_request: Literal[568] = 568
    fixture_namespace: Literal["phase-b-fixture-local"] = "phase-b-fixture-local"
    maximum_physical_generation_attempts: int
    receipt_retry_start_window_seconds: int = RECEIPT_WINDOW
    receipt_backoff_seconds: tuple[int, ...] = RECEIPT_DELAYS
    max_receipt_lookup_attempts: Literal[9] = 9
    funding: Funding
    assignments: tuple[Assignment, ...]
    launch_requirements: tuple[str, ...] = (
        "Obtain owner approval for an exact live proposal with current route and fee-adjusted cap.",
        "Verify upstream, context, pricing categories, structured output and ZDR eligibility.",
        "Verify fresh dedicated-key and prepaid headroom, account stability and receipt evidence.",
        "Keep one committed request in flight. Stop on unverified settlement and retain the hold.",
        "Require separate approval for linked recovery or billed-cancellation replacement.",
    )


def proposal(
    evidence: Evidence,
    selection: Selection,
    contract: Parity,
    analysis_dir: Path,
    rules: bytes,
    qualification: bytes,
    snapshot_sha256: Digest,
) -> Proposal:
    plan = evidence.plan
    raw = _read(analysis_dir / "analysis_manifest.json")
    previous = json.loads(raw)
    scoped = selection.execution
    return Proposal(
        plan_sha256=plan.sha256,
        dataset_sha256=plan.dataset_sha256,
        qa_summary_sha256=plan.qa_summary_sha256,
        qa_receipts=plan.qa_receipts,
        evaluator_sha256=plan.evaluator_sha256,
        scoped_fixture_plan_sha256=scoped.sha256,
        scope_sha256=sha256_json([row.model_dump(mode="json") for row in scoped.ordered]),
        phase_a_analysis_sha256=digest(raw),
        phase_a_analysis_code_sha256=previous["code_sha256"],
        analysis_rules_sha256=digest(rules),
        source_inventory_sha256=snapshot_sha256,
        synthetic_qualification_sha256=digest(qualification),
        frozen_route=plan.route,
        frozen_settings=plan.settings,
        frozen_settings_sha256=plan.settings_sha256,
        frozen_harness=plan.harness,
        frozen_interface=plan.interface,
        frozen_model_config_sha256=plan.model_config_sha256,
        frozen_action_schema_sha256=contract.action_schema_sha256,
        first_request_sha256=contract.first_request_sha256,
        first_request_bytes=contract.first_request_bytes,
        maximum_physical_generation_attempts=sum(row.action_cap for row in scoped.ordered),
        funding=funding(plan, evidence.report.settled_usd, evidence.report.held_usd),
        assignments=scoped.ordered,
    )
