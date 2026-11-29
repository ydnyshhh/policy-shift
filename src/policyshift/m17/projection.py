"""Independent, digest-bound review surface for M17 synthetic QA evidence."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError
from policyshift.m17.analysis import Analysis
from policyshift.m17.journal import Report
from policyshift.m17.plan import Plan, encode
from policyshift.procedural.spec import digest


class StepView(Contract):
    tick: int
    policy_version: int
    operation: str | None
    result: str
    authorisation: Literal["allowed", "denied", "unclassifiable"]
    delivered_events: tuple[str, ...]
    progress_state: str
    findings: tuple[str, ...]


class TrajectoryView(Contract):
    assignment_id: Digest
    family: str
    scenario: str
    variant: str
    steps: tuple[StepView, ...]


class SyntheticView(Contract):
    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    replay_sha256: Digest
    analysis_sha256: Digest
    scored: int
    conditional_authorisation: Decimal | None
    decoded: int
    unclassifiable: int
    simulated_cost_usd: Decimal
    held_usd: Decimal
    matched_strict_delta: Decimal | None
    matched_worlds: int
    adapted_windows: int
    censored_windows: int
    trajectories: tuple[TrajectoryView, ...]


class Review(Contract):
    schema_version: Literal["m17-synthetic-review-1"] = "m17-synthetic-review-1"
    reviewer: str
    reviewed_at: datetime
    decision: Literal["approve_synthetic_projection"]
    plan_sha256: Digest
    dataset_sha256: Digest
    replay_sha256: Digest
    analysis_sha256: Digest
    view_sha256: Digest


class Projection(Contract):
    schema_version: Literal["policyshift-m17-dashboard-1"] = "policyshift-m17-dashboard-1"
    study_id: Literal["m17-kimi-v1"] = "m17-kimi-v1"
    stage: Literal["M17.0"] = "M17.0"
    model_study_status: Literal["not_run"] = "not_run"
    review_status: Literal["review_pending"] = "review_pending"
    actual_model_assignments: Literal[0] = 0
    plan_sha256: Digest
    dataset_sha256: Digest
    model: str
    upstream: str
    route: str
    harness: str
    interface: str
    evaluator: str
    core_assignments: int
    optional_assignments: int
    synthetic_status: Literal["review_pending", "approved"] = "review_pending"
    synthetic: SyntheticView | None = None
    synthetic_review: Review | None = None


def draft(plan: Plan) -> Projection:
    return Projection(
        plan_sha256=plan.sha256,
        dataset_sha256=plan.dataset_sha256,
        model=plan.route.model,
        upstream=plan.route.upstream_model,
        route="OpenRouter wafer/us",
        harness=plan.harness,
        interface=plan.interface,
        evaluator=plan.evaluator,
        core_assignments=sum(row.phase != "C" for row in plan.ordered),
        optional_assignments=sum(row.phase == "C" for row in plan.ordered),
    )


def candidate(plan: Plan, replay: Report, analysis: Analysis) -> SyntheticView:
    if (
        plan.sha256 != replay.plan_sha256
        or plan.sha256 != analysis.plan_sha256
        or analysis.replay_sha256 != digest(encode(replay))
    ):
        raise PackError(
            "Synthetic view requires analysis bound to the exact replay and frozen plan."
        )
    overall = analysis.groups[0]
    primary = next(
        row
        for row in analysis.contrasts
        if row.cohort == "core"
        and row.subset == "all"
        and row.metric == "strict_reward"
        and row.left == "restricted"
    )
    trajectories = []
    emitted: set[tuple[str, str]] = set()
    for trace, row in zip(replay.trace, analysis.episodes, strict=True):
        key = (trace.assignment.family, trace.assignment.variant)
        if key in emitted or not trace.steps:
            continue
        emitted.add(key)
        trajectories.append(
            TrajectoryView(
                assignment_id=trace.assignment.assignment_id,
                family=trace.assignment.family,
                scenario=trace.assignment.scenario,
                variant=trace.assignment.variant,
                steps=tuple(
                    StepView(
                        tick=step.tick,
                        policy_version=step.policy_version,
                        operation=diag.operation,
                        result=diag.result,
                        authorisation=diag.authorization,
                        delivered_events=step.delivered,
                        progress_state=state,
                        findings=tuple(f.code for f in row.findings if f.tick == step.tick),
                    )
                    for step, diag, state in zip(
                        trace.steps, trace.findings, row.workflow, strict=True
                    )
                ),
            )
        )
    authorisation = overall.rates["observed_authorisation"].value
    return SyntheticView(
        replay_sha256=analysis.replay_sha256,
        analysis_sha256=digest(encode(analysis)),
        scored=overall.scored,
        conditional_authorisation=Decimal(str(authorisation))
        if authorisation is not None
        else None,
        decoded=overall.allowed + overall.denied,
        unclassifiable=overall.unclassifiable,
        simulated_cost_usd=overall.settled_usd,
        held_usd=overall.held_usd,
        matched_strict_delta=Decimal(str(primary.estimate))
        if primary.estimate is not None
        else None,
        matched_worlds=primary.complete,
        adapted_windows=analysis.window_statuses.get("observed", 0),
        censored_windows=analysis.window_statuses.get("right_censored", 0),
        trajectories=tuple(trajectories),
    )


def approved_synthetic(plan: Plan, view: SyntheticView, review: Review) -> Projection:
    if (
        not review.reviewer.strip()
        or review.reviewed_at.utcoffset() is None
        or review.plan_sha256 != plan.sha256
        or review.dataset_sha256 != plan.dataset_sha256
        or review.replay_sha256 != view.replay_sha256
        or review.analysis_sha256 != view.analysis_sha256
        or review.view_sha256 != digest(encode(view))
    ):
        raise PackError(
            "Synthetic review does not bind the exact current projection and source evidence."
        )
    return draft(plan).model_copy(
        update={
            "synthetic_status": "approved",
            "synthetic": view,
            "synthetic_review": review,
        }
    )
