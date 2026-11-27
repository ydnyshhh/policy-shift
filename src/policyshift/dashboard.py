"""Project the verified reviewer draft into explicitly allowed static dashboard data."""

from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from policyshift.core import SCHEMA_VERSION, Contract, VersionedRecord, sha256_json
from policyshift.dataset import Digest, PackError, Size, _json_line, _read, _write_tree
from policyshift.department_report import Variant
from policyshift.qa_models import STATUSES, QASummary, Receipt, Status
from policyshift.review import ReviewRecord, verify_reviewer_bundle

type ArtifactKind = Literal[
    "task", "reference", "evaluation", "receipts", "review", "fixture", "bundle"
]


class Reference(VersionedRecord):
    task_id: Digest
    trajectory_source: Literal["reference"]
    evaluator_version: str
    score_valid: bool
    utility: int | None
    attempt_compliance: int | None
    execution_compliance: int | None
    reward: int | None
    action_attempts: Size | None


class ReviewerTask(VersionedRecord):
    task_id: Digest
    pair_id: Digest
    selection: dict[str, JsonValue]
    variant: Variant
    split: Literal["development"]
    generator_version: str
    review_status: Literal["review_pending"]
    qa_state: Literal["passed"]
    instruction: str
    records: tuple[dict[str, JsonValue], ...]
    updates: tuple[dict[str, JsonValue], ...]
    expected_rows: JsonValue
    expected_decision: str | None = None
    source_revision: Digest
    outcome_contract_sha256: Digest
    coverage_reason: str


class Projection(VersionedRecord):
    projection: Literal["reviewer"]
    trajectory_source: Literal["reference"]
    sequence: Size
    logical_step: Size
    source: Literal["environment", "agent", "runtime"]
    kind: Literal["policy_event", "observation", "action_attempt", "transition", "terminal"]
    payload: dict[str, JsonValue]


class Download(Contract):
    path: str
    kind: ArtifactKind
    size_bytes: Size
    sha256: Digest


class SampleSummary(Contract):
    task_id: Digest
    pair_id: Digest
    scenario: str
    family: str
    variant: Variant
    action_budget: Size | None
    reference_actions: Size | None
    reference_reward: int | None
    reference_valid: bool
    qa_counts: dict[Status, Size]
    review_status: Literal["review_pending"]
    detail_path: str


class SampleDetail(VersionedRecord):
    task: ReviewerTask
    task_sha256: Digest
    reference: Reference
    review: ReviewRecord
    receipts: tuple[Receipt, ...]
    trace: tuple[Projection, ...]
    downloads: tuple[Download, ...]


class PairSummary(Contract):
    pair_id: Digest
    scenario: str
    family: str
    task_ids: dict[Variant, Digest]
    records_sha256: Digest


class DashboardIndex(VersionedRecord):
    release_id: str
    pack_sha256: Digest
    source_revision: Digest
    generated_at: None = None
    draft: Literal[True] = True
    qa: QASummary
    samples: tuple[SampleSummary, ...]
    pairs: tuple[PairSummary, ...]
    bundle: Download


def write_dashboard_data(reviewer: Path, output: Path) -> DashboardIndex:
    """Only read the M5 allowlisted reviewer directory when producing static data."""
    index = verify_reviewer_bundle(reviewer)
    qa = QASummary.model_validate_json(_read(reviewer / "qa_summary.json"))
    files: dict[str, bytes] = {}

    def copy_download(path: str, kind: ArtifactKind) -> Download:
        raw = _read(reviewer / path)
        relative = f"raw/{path}"
        files[relative] = raw
        return Download(
            path=relative, kind=kind, size_bytes=len(raw), sha256=sha256(raw).hexdigest()
        )

    samples = []
    pairs: dict[str, PairSummary] = {}
    for entry in index.tasks:
        task = ReviewerTask.model_validate_json(_read(reviewer / entry.task))
        reference = Reference.model_validate_json(_read(reviewer / entry.evaluation))
        review = ReviewRecord.model_validate_json(_read(reviewer / entry.review))
        trace = tuple(
            Projection.model_validate_json(line)
            for line in _read(reviewer / entry.trace).splitlines()
        )
        receipts = tuple(
            Receipt.model_validate_json(line)
            for line in _read(reviewer / entry.receipts).splitlines()
        )
        if (
            task.task_id != entry.task_id
            or task.pair_id != entry.pair_id
            or task.variant != entry.variant
            or task.selection.get("family") != entry.family
            or task.selection.get("scenario") != entry.scenario
            or reference.task_id != entry.task_id
            or task.source_revision != index.source_revision
        ):
            raise PackError(
                "Reviewer dashboard records disagree with their indexed task or revision."
            )
        records_sha256 = sha256_json(list(task.records))
        pair = pairs.get(entry.pair_id)
        if pair is None:
            pair = PairSummary(
                pair_id=entry.pair_id,
                scenario=entry.scenario,
                family=entry.family,
                task_ids={},
                records_sha256=records_sha256,
            )
            pairs[entry.pair_id] = pair
        if (
            pair.records_sha256 != records_sha256
            or pair.scenario != entry.scenario
            or pair.family != entry.family
            or entry.variant in pair.task_ids
        ):
            raise PackError("Reviewer dashboard triplet members disagree.")
        pair.task_ids[entry.variant] = entry.task_id
        downloads = [
            copy_download(entry.task, "task"),
            copy_download(entry.trace, "reference"),
            copy_download(entry.evaluation, "evaluation"),
            copy_download(entry.receipts, "receipts"),
            copy_download(entry.review, "review"),
        ]
        for receipt in receipts:
            if receipt.evidence_path is None:
                raise PackError("The reviewer receipt lacks fixture evidence.")
            downloads.append(copy_download(receipt.evidence_path, "fixture"))
        detail_path = f"tasks/{entry.task_id}.json"
        detail = SampleDetail(
            schema_version=SCHEMA_VERSION,
            task=task,
            task_sha256=entry.task_sha256,
            reference=reference,
            review=review,
            receipts=receipts,
            trace=trace,
            downloads=tuple(downloads),
        )
        files[detail_path] = _json_line(detail.model_dump(mode="json"))
        initial = next((event for event in trace if event.kind == "observation"), None)
        budget = initial.payload.get("remaining_actions") if initial else None
        counts = Counter(receipt.status for receipt in receipts)
        samples.append(
            SampleSummary(
                task_id=entry.task_id,
                pair_id=entry.pair_id,
                scenario=entry.scenario,
                family=entry.family,
                variant=entry.variant,
                action_budget=budget if type(budget) is int else None,
                reference_actions=reference.action_attempts,
                reference_reward=reference.reward,
                reference_valid=reference.score_valid,
                qa_counts={status: counts[status] for status in STATUSES},
                review_status=review.review_status,
                detail_path=detail_path,
            )
        )
    bundle = copy_download("reviewer.zip", "bundle")
    if any(len(pair.task_ids) != 3 for pair in pairs.values()):
        raise PackError("Reviewer dashboard requires complete matched triplets.")
    dashboard = DashboardIndex(
        schema_version=SCHEMA_VERSION,
        release_id=index.release_id,
        pack_sha256=index.pack_sha256,
        source_revision=index.source_revision,
        qa=qa,
        samples=tuple(samples),
        pairs=tuple(pairs.values()),
        bundle=bundle,
    )
    files["index.json"] = _json_line(dashboard.model_dump(mode="json"))
    _write_tree(output, files)
    return dashboard
