"""Build the allowlisted local research dashboard projection from verified evidence."""

import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field

from policyshift.core import Contract, unique_json_keys
from policyshift.dataset import Digest, PackError, _json_line, _read, verify_dataset
from policyshift.procedural.pack import verify as verify_procedural
from policyshift.procedural.qa import verify_qa
from policyshift.procedural.spec import Complexity, digest
from policyshift.qa import inspect_qa
from policyshift.research import followup_live
from policyshift.research.followup import VERSIONS
from policyshift.research.followup import build as build_followup
from policyshift.research.followup import verify as verify_followup
from policyshift.research.interface import InterfaceVersion
from policyshift.research.studies import Input as StudyInput
from policyshift.research.studies import StudyView, project
from policyshift.study.offline import Contrast
from policyshift.study.plan import ARMS, Arm, load
from policyshift.study_live.collection import Report, verify


class GateCounts(Contract):
    passed: int
    failed: int
    invalid: int
    not_run: int
    not_applicable: int


class DatasetVersion(Contract):
    version: Literal["1.0", "2.0"]
    release_id: str
    manifest_sha256: Digest
    tasks: int
    matched_triplets: int
    families: int
    qa_status: Literal["passed", "blocked"]
    qa: GateCounts
    review_status: Literal["review_pending"] = "review_pending"


class DifficultyProfile(Contract):
    seed: int
    tasks: int
    relevant: int
    distractors: int
    items: int
    depth: int
    event_slots: int
    approval_steps_min: int
    approval_steps_max: int


class PendingResults(Contract):
    status: Literal["review_pending"] = "review_pending"


class ArmMetrics(Contract):
    arm: Arm
    assigned: int
    score_valid: int
    full_utility: int
    full_reward: int
    full_attempt_compliance: int
    full_execution_compliance: int
    malformed_actions: int


class CommissioningProjection(Contract):
    scope: Literal["commissioning"] = "commissioning"
    model: str
    plan_sha256: Digest
    by_arm: tuple[ArmMetrics, ...]
    contrasts: tuple[Contrast, ...]


class InterfaceMetrics(Contract):
    interface: InterfaceVersion
    score_valid: int
    assigned: int
    mean_format_valid_share: float
    full_utility: int
    full_strict_reward: int
    malformed_actions: int


class WorldContrast(Contract):
    seed: int
    score_valid: int
    candidate_minus_baseline: float


class FollowupProjection(Contract):
    scope: Literal["matched_followup"] = "matched_followup"
    model: str
    plan_sha256: Digest
    by_interface: tuple[InterfaceMetrics, ...]
    worlds: tuple[WorldContrast, ...]
    primary_mean_difference: float


type Projection = Annotated[
    CommissioningProjection | FollowupProjection, Field(discriminator="scope")
]


class ApprovedResults(Contract):
    status: Literal["approved"] = "approved"
    source: Literal["openrouter_model_episode"] = "openrouter_model_episode"
    projection: Projection


class ProjectionApproval(Contract):
    """Reviewer-supplied record scoped to one version of the aggregate projection."""

    scope: Literal["policyshift-research-1"]
    decision: Literal["approved"]
    reviewer_id: Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")]
    reviewed_at: AwareDatetime
    journal_sha256: Digest
    plan_sha256: Digest
    projection_sha256: Digest


class ProjectionCandidate(Contract):
    review_status: Literal["review_pending"] = "review_pending"
    journal_sha256: Digest
    projection_sha256: Digest
    projection: Projection


@dataclass(frozen=True)
class RunInput:
    plan: Path
    run: Path
    followup: Path | None = None


class Index(Contract):
    schema_version: Literal["policyshift-research-1"] = "policyshift-research-1"
    datasets: tuple[DatasetVersion, DatasetVersion]
    procedural_profiles: tuple[DifficultyProfile, ...]
    model_results: Annotated[PendingResults | ApprovedResults, Field(discriminator="status")]
    studies: tuple[StudyView, ...] | None = None


def _gates(rows: Iterable[tuple[str, int]]) -> GateCounts:
    counts = dict(rows)
    return GateCounts(
        passed=counts.get("passed", 0),
        failed=counts.get("failed", 0),
        invalid=counts.get("invalid", 0),
        not_run=counts.get("not_run", 0),
        not_applicable=counts.get("not_applicable", 0),
    )


def _profile(seed: int, cases: list[Complexity]) -> DifficultyProfile:
    common = cases[0].model_dump(exclude={"approval_steps"})
    if any(case.model_dump(exclude={"approval_steps"}) != common for case in cases):
        raise PackError("The realized difficulty profile varies across tasks of one seed.")
    return DifficultyProfile(
        seed=seed,
        tasks=len(cases),
        approval_steps_min=min(case.approval_steps for case in cases),
        approval_steps_max=max(case.approval_steps for case in cases),
        **common,
    )


def _commissioning(report: Report) -> CommissioningProjection:
    if (
        report.ending.reason is not None
        or not report.account_reconciled
        or report.requests_reserved != report.responses_verified
        or len(report.assignment_results) != report.assigned
        or sum(group.score_valid for group in report.by_arm.values()) != report.assigned
    ):
        raise PackError("The report is missing complete and settled commissioning evidence.")
    return CommissioningProjection(
        model=report.model,
        plan_sha256=report.plan_sha256,
        by_arm=tuple(
            ArmMetrics(
                arm=arm,
                assigned=group.assigned,
                score_valid=group.score_valid,
                full_utility=group.full_utility,
                full_reward=group.full_reward,
                full_attempt_compliance=round(
                    (group.attempt_compliance_mean or 0) * group.score_valid
                ),
                full_execution_compliance=round(
                    (group.execution_compliance_mean or 0) * group.score_valid
                ),
                malformed_actions=group.malformed_actions,
            )
            for arm in ARMS
            for group in (report.by_arm[arm],)
        ),
        contrasts=report.contrasts,
    )


def _matched(report: followup_live.Report, model: str) -> FollowupProjection:
    if (
        report.source != "openrouter_model_episode"
        or report.ending.reason is not None
        or not report.account_reconciled
        or report.usage.reserved != report.usage.settled
        or len(report.results) != 12
        or any(row.status != "score_valid" for row in report.results)
        or report.primary_mean_difference is None
    ):
        raise PackError("The report is missing complete and settled matched follow-up evidence.")
    arms = []
    for interface in VERSIONS:
        group = report.by_interface[interface]
        if group.mean_format_valid_share is None:
            raise PackError("The matched follow-up is missing an interface estimate.")
        arms.append(
            InterfaceMetrics(
                interface=interface,
                score_valid=group.score_valid,
                assigned=group.assigned,
                mean_format_valid_share=group.mean_format_valid_share,
                full_utility=group.full_utility,
                full_strict_reward=group.full_strict_reward,
                malformed_actions=group.malformed_actions_scored,
            )
        )
    worlds = []
    for world in report.worlds:
        if world.candidate_minus_baseline is None:
            raise PackError("The matched follow-up is missing a complete world contrast.")
        worlds.append(
            WorldContrast(
                seed=world.seed,
                score_valid=world.score_valid,
                candidate_minus_baseline=world.candidate_minus_baseline,
            )
        )
    return FollowupProjection(
        model=model,
        plan_sha256=report.plan_sha256,
        by_interface=tuple(arms),
        worlds=tuple(worlds),
        primary_mean_difference=report.primary_mean_difference,
    )


def projection_candidate(dataset: Path, qa: Path, inputs: RunInput) -> ProjectionCandidate:
    """Verify retained local evidence and produce a reviewer-only candidate."""
    parent, tasks = load(dataset, inputs.plan, qa)
    journal = inputs.run / (
        "commissioning.sqlite3" if inputs.followup is None else followup_live.JOURNAL
    )
    journal_sha = digest(_read(journal))
    if inputs.followup is None:
        commissioning = verify(parent, tasks, inputs.run)
        projection: Projection = _commissioning(commissioning)
        summary = commissioning.model_dump(mode="json")
    else:
        plan = build_followup(parent, tasks)
        verify_followup(plan, inputs.followup)
        followup = followup_live.verify(plan, tasks, inputs.run)
        projection = _matched(followup, plan.route.model)
        summary = followup.model_dump(mode="json")
    if (
        _json_line(summary) != _read(inputs.run / "summary.json")
        or digest(_read(journal)) != journal_sha
    ):
        raise PackError("The replayed run does not match the retained evidence.")
    return ProjectionCandidate(
        journal_sha256=journal_sha,
        projection_sha256=digest(_json_line(projection.model_dump(mode="json"))),
        projection=projection,
    )


def _reviewed(candidate: ProjectionCandidate, approval_file: Path) -> ApprovedResults:
    raw = _read(approval_file)
    json.loads(raw, object_pairs_hook=unique_json_keys)
    approval = ProjectionApproval.model_validate_json(raw)
    if (
        approval.plan_sha256 != candidate.projection.plan_sha256
        or approval.journal_sha256 != candidate.journal_sha256
        or approval.projection_sha256 != candidate.projection_sha256
    ):
        raise PackError("The review record does not match the verified run and projection.")
    return ApprovedResults(projection=candidate.projection)


def build_index(
    legacy_dataset: Path,
    legacy_qa: Path,
    procedural_dataset: Path,
    procedural_qa: Path,
    *,
    reviewed_run: tuple[RunInput, Path] | None = None,
    study_approvals: tuple[tuple[StudyInput, Path], ...] | None = None,
) -> Index:
    legacy = verify_dataset(legacy_dataset)
    legacy_report, _ = inspect_qa(legacy, legacy_qa)
    procedural = verify_procedural(procedural_dataset)
    procedural_report = verify_qa(procedural_dataset, procedural_qa)
    if legacy_report.automated_status != "passed":
        raise PackError("The research dashboard requires verified legacy automated gates.")
    profiles: dict[int, list[Complexity]] = defaultdict(list)
    for case in procedural.cases:
        profiles[case.task.seed].append(case.task.complexity)
    return Index(
        datasets=(
            DatasetVersion(
                version="1.0",
                release_id=legacy.manifest.release_id,
                manifest_sha256=legacy.manifest_sha256,
                tasks=legacy.manifest.task_count,
                matched_triplets=legacy.manifest.pair_count,
                families=len(legacy.manifest.family_counts),
                qa_status=legacy_report.automated_status,
                qa=_gates(legacy_report.counts.items()),
            ),
            DatasetVersion(
                version="2.0",
                release_id=procedural.manifest.config.release_id,
                manifest_sha256=procedural.sha256,
                tasks=procedural.manifest.task_count,
                matched_triplets=procedural.manifest.pair_count,
                families=len({case.task.family for case in procedural.cases}),
                qa_status=procedural_report.status,
                qa=_gates(procedural_report.counts.items()),
            ),
        ),
        procedural_profiles=tuple(_profile(seed, profiles[seed]) for seed in sorted(profiles)),
        model_results=(
            _reviewed(
                projection_candidate(procedural_dataset, procedural_qa, reviewed_run[0]),
                reviewed_run[1],
            )
            if reviewed_run
            else PendingResults()
        ),
        studies=project(procedural_dataset, procedural_qa, study_approvals)
        if study_approvals is not None
        else None,
    )
