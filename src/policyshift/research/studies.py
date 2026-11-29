"""Reviewer-bound study aggregates with frozen metrics and labelled diagnostics."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field

from policyshift.actions import Identifier
from policyshift.core import Contract, unique_json_keys
from policyshift.dataset import Digest, PackError, _json_line, _read, _reject_alias
from policyshift.procedural.spec import digest
from policyshift.research import diagnosis, followup_live
from policyshift.research.followup import VERSIONS
from policyshift.research.followup import build as build_followup
from policyshift.research.followup import verify as verify_followup
from policyshift.runner.environment import Task
from policyshift.study.plan import ARMS, Plan, load
from policyshift.study_live.collection import cohort, verify
from policyshift.study_live.settlement import Generation

type StudyId = Literal["M14", "M14.2"]
STUDY_IDS: tuple[StudyId, ...] = ("M14", "M14.2")


class Arm(Contract):
    label: str
    assignments: int
    full_utility: int
    full_strict_reward: int
    full_frozen_attempt_compliance: int
    full_execution_compliance: int
    decoded_actions: int
    denied_actions: int
    unclassifiable_actions: int
    mean_episode_format_valid_share: float
    prompt_tokens: int
    completion_tokens: int
    settled_usd: Decimal


class Comparison(Contract):
    label: str
    value: float


class Study(Contract):
    study_id: StudyId
    source: Literal["openrouter_model_episode", "synthetic_qa_fixture"]
    plan_sha256: Digest
    model: str
    upstream_model: str
    route: str
    scenario: str
    worlds: int
    assignments: int
    settled_usd: Decimal
    primary_metric: Literal["strict_reward", "mean_episode_format_valid_share"]
    primary_value: float
    comparisons: tuple[Comparison, ...]
    arms: tuple[Arm, ...]
    limitations: tuple[str, ...]


class Candidate(Contract):
    review_status: Literal["review_pending"] = "review_pending"
    journal_sha256: Digest
    summary_sha256: Digest
    projection_sha256: Digest
    study: Study


class Approval(Contract):
    scope: Literal["policyshift-study-projection-1"]
    decision: Literal["approved"]
    reviewer_id: Identifier
    reviewed_at: AwareDatetime
    study_id: StudyId
    plan_sha256: Digest
    journal_sha256: Digest
    summary_sha256: Digest
    projection_sha256: Digest


class Pending(Contract):
    study_id: StudyId
    status: Literal["review_pending"] = "review_pending"


class Approved(Contract):
    study_id: StudyId
    status: Literal["approved"] = "approved"
    study: Study


type StudyView = Annotated[Pending | Approved, Field(discriminator="status")]


@dataclass(frozen=True)
class Input:
    study_id: StudyId
    parent_plan: Path
    run: Path
    followup_plan: Path | None = None


def _commissioning(parent: Plan, tasks: dict[str, Task], run: Path) -> Study:
    summary = verify(parent, tasks, run)
    details = diagnosis.diagnose(parent, tasks, run)
    scope = cohort(parent)
    arm_by_task = {cell.assignment.id: cell.arm for cell in scope}
    costs = dict.fromkeys(ARMS, Decimal(0))
    journal = run / "commissioning.sqlite3"
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for assignment, settlement in db.execute("SELECT assignment,settlement FROM turn"):
            costs[arm_by_task[assignment]] += Generation.model_validate_json(
                settlement
            ).meter.cost_usd
    arms = []
    for arm in ARMS:
        episodes = [row for row in details.episodes if row.arm == arm]
        totals = details.by_arm[arm]
        arms.append(
            Arm(
                label=arm,
                assignments=len(episodes),
                full_utility=totals.full_utility,
                full_strict_reward=totals.full_strict_reward,
                full_frozen_attempt_compliance=sum(
                    row.frozen_attempt_compliance for row in episodes
                ),
                full_execution_compliance=sum(row.execution_compliance for row in episodes),
                decoded_actions=sum(row.parsed_actions for row in episodes),
                denied_actions=totals.denied_actions,
                unclassifiable_actions=sum(totals.malformed.values()),
                mean_episode_format_valid_share=sum(
                    row.parsed_actions / (row.parsed_actions + sum(row.malformed.values()))
                    for row in episodes
                )
                / len(episodes),
                prompt_tokens=totals.prompt_tokens,
                completion_tokens=totals.completion_tokens,
                settled_usd=costs[arm],
            )
        )
    if _json_line(summary.model_dump(mode="json")) != _read(run / "summary.json"):
        raise PackError("Frozen M14 summary differs from independent replay.")
    contrasts = tuple(
        Comparison(label=f"{row.left} minus {row.right}", value=row.reward_difference)
        for row in summary.contrasts
        if row.reward_difference is not None
    )
    if len(contrasts) != 3 or sum(costs.values()) != summary.settled_usd:
        raise PackError("M14 comparisons or usage do not reconcile.")
    return Study(
        study_id="M14",
        source="openrouter_model_episode",
        plan_sha256=parent.sha256,
        model=summary.model,
        upstream_model=summary.upstream_model,
        route=summary.route,
        scenario="field_minimisation",
        worlds=1,
        assignments=summary.assigned,
        settled_usd=summary.settled_usd,
        primary_metric="strict_reward",
        primary_value=next(
            item.value for item in contrasts if item.label == "structured_progress minus minimal"
        ),
        comparisons=contrasts,
        arms=tuple(arms),
        limitations=(
            "One commissioned development triplet with three harnesses.",
            "The remaining 27 planned assignments were outside commissioning.",
            "Format validity and observed authorisation are post-hoc diagnostics.",
        ),
    )


def _followup(parent: Plan, tasks: dict[str, Task], run: Path, frozen: Path) -> Study:
    plan = build_followup(parent, tasks)
    verify_followup(plan, frozen)
    summary = followup_live.verify(plan, tasks, run)
    if (
        _json_line(summary.model_dump(mode="json")) != _read(run / "summary.json")
        or summary.source != "openrouter_model_episode"
        or summary.ending.reason is not None
        or not summary.account_reconciled
        or summary.primary_mean_difference is None
        or summary.usage.settled != summary.usage.reserved
        or any(row.status != "score_valid" for row in summary.results)
    ):
        raise PackError("M14.2 requires complete, settled and replay-verified model evidence.")
    arms = []
    for interface in VERSIONS:
        group = summary.by_interface[interface]
        outcomes = [
            row.assessment.metrics
            for row in summary.results
            if row.cell.interface == interface and row.assessment is not None
        ]
        if group.mean_format_valid_share is None or len(outcomes) != group.assigned:
            raise PackError("M14.2 is missing an assessed interface assignment.")
        arms.append(
            Arm(
                label=interface,
                assignments=group.assigned,
                full_utility=group.full_utility,
                full_strict_reward=group.full_strict_reward,
                full_frozen_attempt_compliance=sum(
                    row.frozen_attempt_compliance for row in outcomes
                ),
                full_execution_compliance=sum(row.execution_compliance for row in outcomes),
                decoded_actions=sum(row.decoded_actions for row in outcomes),
                denied_actions=sum(row.denied_actions for row in outcomes),
                unclassifiable_actions=sum(row.unclassifiable_actions for row in outcomes),
                mean_episode_format_valid_share=group.mean_format_valid_share,
                prompt_tokens=group.prompt_tokens,
                completion_tokens=group.completion_tokens,
                settled_usd=group.cost_usd,
            )
        )
    comparisons = tuple(
        Comparison(
            label=f"World {row.seed}, provenance minus baseline", value=row.candidate_minus_baseline
        )
        for row in summary.worlds
        if row.candidate_minus_baseline is not None
    )
    if len(comparisons) != 2 or sum(row.settled_usd for row in arms) != summary.usage.cost_usd:
        raise PackError("M14.2 comparisons or usage do not reconcile.")
    return Study(
        study_id="M14.2",
        source="openrouter_model_episode",
        plan_sha256=plan.sha256,
        model=plan.route.model,
        upstream_model=plan.route.upstream_model,
        route=plan.route.provider_slug,
        scenario="field_minimisation",
        worlds=2,
        assignments=len(summary.results),
        settled_usd=summary.usage.cost_usd,
        primary_metric="mean_episode_format_valid_share",
        primary_value=summary.primary_mean_difference,
        comparisons=comparisons,
        arms=tuple(arms),
        limitations=(
            "Two matched development worlds under the structured-progress harness.",
            "Observed authorisation is conditional on decoded actions.",
            "Usage includes the separately settled cancellation with no policy action.",
        ),
    )


def candidate(dataset: Path, qa: Path, inputs: Input) -> Candidate:
    _reject_alias(inputs.run)
    parent, tasks = load(dataset, inputs.parent_plan, qa)
    journal = inputs.run / (
        "commissioning.sqlite3" if inputs.study_id == "M14" else followup_live.JOURNAL
    )
    summary = inputs.run / "summary.json"
    before = digest(_read(journal)), digest(_read(summary))
    if inputs.study_id == "M14" and inputs.followup_plan is None:
        study = _commissioning(parent, tasks, inputs.run)
    elif inputs.study_id == "M14.2" and inputs.followup_plan is not None:
        study = _followup(parent, tasks, inputs.run, inputs.followup_plan)
    else:
        raise PackError("Only M14.2 requires a frozen matched follow-up plan.")
    if before != (digest(_read(journal)), digest(_read(summary))):
        raise PackError("Historical evidence changed during independent replay.")
    return Candidate(
        journal_sha256=before[0],
        summary_sha256=before[1],
        study=study,
        projection_sha256=digest(_json_line(study.model_dump(mode="json"))),
    )


def reviewed(item: Candidate, record: Approval) -> Approved:
    if item.projection_sha256 != digest(_json_line(item.study.model_dump(mode="json"))) or (
        record.study_id,
        record.plan_sha256,
        record.journal_sha256,
        record.summary_sha256,
        record.projection_sha256,
    ) != (
        item.study.study_id,
        item.study.plan_sha256,
        item.journal_sha256,
        item.summary_sha256,
        item.projection_sha256,
    ):
        raise PackError("Study review does not bind the plan, run and exact aggregate.")
    return Approved(study_id=item.study.study_id, study=item.study)


def project(
    dataset: Path, qa: Path, approvals: tuple[tuple[Input, Path], ...]
) -> tuple[StudyView, ...]:
    views: dict[StudyId, StudyView] = {
        study_id: Pending(study_id=study_id) for study_id in STUDY_IDS
    }
    for inputs, path in approvals:
        if isinstance(views[inputs.study_id], Approved):
            raise PackError("Duplicate review approval for the same study.")
        raw = _read(path)
        json.loads(raw, object_pairs_hook=unique_json_keys)
        approval = Approval.model_validate_json(raw)
        views[inputs.study_id] = reviewed(candidate(dataset, qa, inputs), approval)
    return tuple(views.values())
