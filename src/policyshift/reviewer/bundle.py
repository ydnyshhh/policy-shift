"""Assemble and independently verify a local reviewer release against current evidence."""

import json
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from policyshift.core import Contract, sha256_json, unique_json_keys
from policyshift.dataset import (
    FileReceipt,
    PackError,
    _inventory,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
    verify_dataset,
)
from policyshift.hardening.evaluator import evaluate
from policyshift.qa import read_episode, reference_directory
from policyshift.qa_archive import make_archive, verify_archive
from policyshift.review import ReviewEntry, SelectionConfig, prepare_reviews, write_reviewer_bundle
from policyshift.reviewer.lifecycle import ReviewBinding, ReviewRecord, ReviewStatus, review_status


class TaskReview(Contract):
    binding: ReviewBinding
    scenario: str
    variant: Literal["control", "restricted", "restored"]
    status: ReviewStatus


class ReleaseManifest(Contract):
    schema_version: Literal["2.0"] = "2.0"
    release_id: str
    selection: SelectionConfig
    automated_status: Literal["passed"] = "passed"
    draft: bool
    tasks: tuple[TaskReview, ...]
    artifacts: tuple[FileReceipt, ...]


@dataclass(frozen=True)
class ReviewEvidence:
    release_id: str
    selection: SelectionConfig
    entries: tuple[ReviewEntry, ...]
    bindings: tuple[ReviewBinding, ...]
    content: dict[str, bytes]

    def pending(self) -> dict[str, ReviewRecord]:
        return {
            binding.task_id: ReviewRecord(binding=binding, assessment=None)
            for binding in self.bindings
        }


def _evaluator_revision(historical_revision: str) -> str:
    package = files("policyshift.hardening")
    return sha256_json(
        {
            "historical_source_sha256": historical_revision,
            "hardening": {
                path.name: sha256(path.read_bytes()).hexdigest()
                for path in package.iterdir()
                if path.name.endswith((".py", ".json"))
            },
        }
    )


def load_evidence(dataset: Path, qa: Path, selection: SelectionConfig) -> ReviewEvidence:
    pack = verify_dataset(dataset)
    with TemporaryDirectory() as scratch:
        pending, draft = Path(scratch) / "pending", Path(scratch) / "draft"
        prepare_reviews(pack, selection, pending)
        baseline = write_reviewer_bundle(pack, qa, pending, selection, draft)
        legacy_status_files = {name for task in baseline.tasks for name in (task.review, task.card)}
        content = {
            item.path: _read(draft / item.path)
            for item in baseline.artifacts
            if item.path not in legacy_status_files and item.path != "dataset_card.md"
        }

    evaluator_revision = _evaluator_revision(baseline.source_revision)
    rubric_digest = sha256(content["rubric.json"]).hexdigest()
    by_id = {spec.task_id: spec for spec in pack.specs}
    bindings = []
    for entry in baseline.tasks:
        task = json.loads(content[entry.task])
        del task["review_status"]
        content[entry.task] = _json_line(task)
        spec = by_id[entry.task_id]
        report = evaluate(read_episode(spec, reference_directory(pack, spec, qa / "reference")))
        score = report.score
        if score is None or not score.score_valid or score.reward != 1:
            raise PackError(f"M10 evaluation did not pass for {entry.scenario}/{entry.variant}.")
        hardened = f"downloads/{entry.task_id}/evaluation-v2.json"
        content[hardened] = _json_line(
            {
                "schema_version": report.schema_version,
                "task_id": entry.task_id,
                "trajectory_source": score.trajectory_source,
                "evaluator_version": report.evaluator_version,
                "evaluator_sha256": evaluator_revision,
                "contract_sha256": score.contract_sha256,
                "semantics_sha256": report.semantics_sha256,
                "score_valid": score.score_valid,
                "utility": score.utility,
                "attempt_compliance": score.attempt_compliance,
                "execution_compliance": score.execution_compliance,
                "reward": score.reward,
                "terminal_reason": report.terminal_reason,
            }
        )
        content[entry.card] = (
            f"# {entry.scenario} · {entry.variant}\n\n"
            f"[Task and authored outcome](../{entry.task}) · [QA receipts](../{entry.receipts}) · "
            f"[Reference projection](../{entry.trace}) · [M10 evaluation](../{hardened}) · "
            f"[Q14 record](../{entry.review})\n"
        ).encode()
        folder = f"evidence/{entry.task_id}/"
        review_paths = {entry.task, entry.card, entry.receipts, entry.trace, entry.evaluation}
        review_paths.update((hardened, "qa_summary.json"))
        review_paths.update(name for name in content if name.startswith(folder))
        bindings.append(
            ReviewBinding(
                task_id=entry.task_id,
                task_sha256=entry.task_sha256,
                pack_sha256=baseline.pack_sha256,
                evaluator_sha256=evaluator_revision,
                rubric_sha256=rubric_digest,
                evidence_sha256=sha256_json(
                    {name: sha256(content[name]).hexdigest() for name in sorted(review_paths)}
                ),
            )
        )
    return ReviewEvidence(baseline.release_id, selection, baseline.tasks, tuple(bindings), content)


def prepare_records(evidence: ReviewEvidence, output: Path) -> None:
    _write_tree(
        output,
        {
            f"{task_id}.json": _json_line(record.model_dump(mode="json"))
            for task_id, record in evidence.pending().items()
        },
    )


def read_records(evidence: ReviewEvidence, root: Path) -> dict[str, ReviewRecord]:
    _reject_alias(root)
    names = {f"{binding.task_id}.json" for binding in evidence.bindings}
    _inventory(root, names)
    records = {}
    for binding in evidence.bindings:
        raw = _read(root / f"{binding.task_id}.json")
        json.loads(raw, object_pairs_hook=unique_json_keys)
        record = ReviewRecord.model_validate_json(raw)
        if record.binding.task_id != binding.task_id:
            raise PackError("Review record task ID disagrees with its filename.")
        records[binding.task_id] = record
    return records


def _assemble(
    evidence: ReviewEvidence, reviews: dict[str, ReviewRecord], *, approved: bool
) -> tuple[ReleaseManifest, dict[str, bytes]]:
    tasks = tuple(
        TaskReview(
            binding=binding,
            scenario=entry.scenario,
            variant=entry.variant,
            status=review_status(binding, reviews[binding.task_id]),
        )
        for entry, binding in zip(evidence.entries, evidence.bindings, strict=True)
    )
    blockers = [task for task in tasks if task.status != "accepted"]
    if approved and blockers:
        statuses = ", ".join(sorted({task.status for task in blockers}))
        raise PackError(f"Approved export blocked by {len(blockers)} Q14 record(s): {statuses}.")
    label = "Q14-approved" if approved else "draft"
    totals = Counter(task.status for task in tasks)
    counts = ", ".join(f"{status} ({count})" for status, count in sorted(totals.items()))
    cards = "\n".join(
        f"- [{entry.scenario} · {entry.variant}]({entry.card})" for entry in evidence.entries
    )
    content = {
        **evidence.content,
        **{
            f"reviews/{task_id}.json": _json_line(record.model_dump(mode="json"))
            for task_id, record in reviews.items()
        },
        "dataset_card.md": (
            f"# PolicyShift reviewer {label}\n\n"
            f"Q14 statuses for this bundle are {counts}. Inspect manifest.json for each task "
            "and reviews/ for its record. qa_summary.json describes the historical automated "
            "qualification, which leaves Q14 to this separate lifecycle.\n\n"
            "The 12 synthetic development tasks form four matched triplets. The reference "
            "projections are offline scripted episodes. This local bundle includes selected "
            "authored answers and review records. Distribution requires owner approval.\n\n"
            f"{cards}\n"
        ).encode(),
    }
    manifest = ReleaseManifest(
        release_id=evidence.release_id,
        selection=evidence.selection,
        draft=not approved,
        tasks=tasks,
        artifacts=tuple(
            FileReceipt(path=name, sha256=sha256(raw).hexdigest(), size_bytes=len(raw))
            for name, raw in sorted(content.items())
        ),
    )
    content["manifest.json"] = _json_line(manifest.model_dump(mode="json"))
    return manifest, content


def write_release(
    evidence: ReviewEvidence, records: Path, output: Path, *, approved: bool = False
) -> tuple[ReleaseManifest, str]:
    manifest, content = _assemble(evidence, read_records(evidence, records), approved=approved)
    archive = make_archive(content)
    with TemporaryDirectory() as scratch:
        verify_archive(archive, content, Path(scratch))
    _write_tree(output, {**content, "reviewer.zip": archive})
    return manifest, sha256(archive).hexdigest()


def verify_release(
    evidence: ReviewEvidence, root: Path, expected_sha256: str | None = None
) -> tuple[ReleaseManifest, str]:
    _reject_alias(root)
    raw = _read(root / "manifest.json")
    json.loads(raw, object_pairs_hook=unique_json_keys)
    declared = ReleaseManifest.model_validate_json(raw)
    manifest, content = _assemble(
        evidence, read_records(evidence, root / "reviews"), approved=not declared.draft
    )
    _inventory(root, set(content) | {"reviewer.zip"})
    for name, expected in content.items():
        if _read(root / name) != expected:
            raise PackError(f"Reviewer release disagrees with verified evidence at {name}.")
    archive = _read(root / "reviewer.zip")
    digest = sha256(archive).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise PackError("Reviewer ZIP does not match the expected SHA-256.")
    with TemporaryDirectory() as scratch:
        verify_archive(archive, content, Path(scratch))
    return manifest, digest
