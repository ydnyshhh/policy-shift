"""Digest-bound Q14 records, reviewer decisions, and rubric enforcement."""

import json
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints

from policyshift.actions import Identifier
from policyshift.core import Contract
from policyshift.dataset import Digest
from policyshift.review import rubric

type Rating = Annotated[int, Field(ge=1, le=5)]
type Decision = Literal["accepted", "revision_required", "rejected"]
type ReviewStatus = Literal["review_pending", "accepted", "revision_required", "rejected", "stale"]


class ReviewBinding(Contract):
    task_id: Digest
    task_sha256: Digest
    pack_sha256: Digest
    evaluator_sha256: Digest
    rubric_sha256: Digest
    evidence_sha256: Digest


class Ratings(Contract):
    correctness: Rating
    ground_truth: Rating
    verifier: Rating
    realism: Rating
    instruction_clarity: Rating
    difficulty: Rating
    metadata: Rating


class Assessment(Contract):
    reviewer_id: Identifier
    reviewed_at: AwareDatetime
    ratings: Ratings
    notes: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    critical_failure: bool
    decision: Decision


class ReviewRecord(Contract):
    schema_version: Literal["2.0"] = "2.0"
    check_id: Literal["Q14"] = "Q14"
    binding: ReviewBinding
    assessment: Assessment | None


def _meets_rubric(assessment: Assessment) -> bool:
    rules = json.loads(rubric())
    ratings = assessment.ratings.model_dump()
    return (
        not assessment.critical_failure
        and all(
            ratings[dimension["id"]] >= rules["critical_minimum"]
            for dimension in rules["dimensions"]
            if dimension["critical"]
        )
        and sum(ratings[dim["id"]] * dim["weight_percent"] for dim in rules["dimensions"])
        >= 5 * rules["weighted_minimum_percent"]
    )


def review_status(current: ReviewBinding, record: ReviewRecord) -> ReviewStatus:
    if record.binding != current:
        return "stale"
    if record.assessment is None:
        return "review_pending"
    decision = record.assessment.decision
    if decision == "accepted" and not _meets_rubric(record.assessment):
        return "revision_required"
    return decision
