"""Digest-bound procedural reviewer candidate built from verified offline evidence."""

import json
from argparse import ArgumentParser
from dataclasses import dataclass
from importlib.resources import files
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from zipfile import BadZipFile, ZipFile

from policyshift.core import Contract, sha256_json, unique_json_keys
from policyshift.dataset import (
    Digest,
    FileReceipt,
    PackError,
    _inventory,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
)
from policyshift.procedural.oracle import Expected, Score, evaluate
from policyshift.procedural.pack import Case, Pair, Task, build, pairs_for, receipts, verify
from policyshift.procedural.qa import Receipt, verify_qa
from policyshift.procedural.runtime import Episode
from policyshift.procedural.spec import Config, Spec, digest
from policyshift.qa_archive import make_archive, verify_archive
from policyshift.qa_models import GATES
from policyshift.review import rubric
from policyshift.reviewer.lifecycle import ReviewBinding, ReviewRecord, ReviewStatus, review_status

SELECTION = (
    ("review_packet", 120203),
    ("purchase_review", 120307),
    ("regional_summary", 120401),
    ("scope_revision", 120511),
)
ARCHIVE = "reviewer-v2.zip"
INDEX = "index.json"


class Sample(Contract):
    task: Task
    binding: ReviewBinding
    status: ReviewStatus


class Detail(Contract):
    task: Task
    spec: Spec
    expected: Expected
    reference: Episode
    score: Score
    qa: tuple[Receipt, ...]


class Manifest(Contract):
    schema_version: Literal["policyshift-procedural-review-1"] = "policyshift-procedural-review-1"
    dataset_sha256: Digest
    config: Config
    qa_revision: Digest
    draft: bool
    samples: tuple[Sample, ...]
    pairs: tuple[Pair, ...]
    artifacts: tuple[FileReceipt, ...]


class DashboardIndex(Contract):
    release: Manifest
    archive: FileReceipt
    manifest: FileReceipt


@dataclass(frozen=True)
class Evidence:
    dataset_sha256: str
    config: Config
    qa_revision: str
    bindings: tuple[ReviewBinding, ...]
    tasks: tuple[Task, ...]
    pairs: tuple[Pair, ...]
    content: dict[str, bytes]


def _encode(value: Contract) -> bytes:
    return _json_line(value.model_dump(mode="json"))


def _curate(cases: tuple[Case, ...]) -> tuple[Case, ...]:
    selected = tuple(
        case
        for scenario, seed in SELECTION
        for case in cases
        if (case.task.scenario, case.task.seed) == (scenario, seed)
    )
    if len(selected) != 12 or len({case.task.family for case in selected}) != 4:
        raise PackError("Curated procedural scope requires four complete families and triplets.")
    return selected


def _evaluator_revision() -> str:
    package = files("policyshift.procedural")
    return sha256_json(
        {
            name: digest(package.joinpath(name).read_bytes())
            for name in ("oracle.py", "reference.py", "runtime.py", "spec.py")
        }
    )


def load_evidence(dataset: Path, qa: Path) -> Evidence:
    pack = verify(dataset)
    verified = verify_qa(dataset, qa)
    if _read(qa / "qa_summary.json") != _encode(verified):
        raise PackError("Procedural QA summary bytes differ from the independent verifier.")
    qualified = {row.path: row for row in verified.artifacts}
    selection = _curate(pack.cases)
    original_rubric = rubric()
    evaluator = _evaluator_revision()
    content = {
        "rubric.json": original_rubric,
        "qa-summary.json": _json_line(verified.model_dump(mode="json", exclude={"artifacts"})),
        "VERIFY.md": (
            "# Verify this local procedural reviewer draft\n\n"
            "Use the PolicyShift checkout and its pinned offline dependencies. "
            "Run `python -m policyshift.reviewer.procedural verify-zip --archive reviewer-v2.zip "
            "--sha256 EXPECTED_SHA256` with the digest obtained separately from the owner. "
            "The verifier reconstructs the dataset from its versioned config, checks every "
            "entry and review binding, and independently replays all curated references.\n\n"
            "Q01–Q13 are from the separately verified complete procedural QA run. "
            "The aggregate pack-level evidence can be regenerated with the procedural build, "
            "qa and verify-qa commands. Fresh QA runs have fresh episode identifiers and require "
            "new Q14 bindings. Q14 is manual. The agent/ directory contains the initial public "
            "observations. Reviewer data, expected phases and trusted schedules are for reviewers. "
            "References are scripted local episodes. All tasks are development examples.\n"
        ).encode(),
    }
    bindings = []
    for case in selection:
        task = case.task
        task_id = task.task_id
        qa_path = f"receipts/{task_id}.jsonl"
        ref_path = f"episodes/{task_id}/reference.json"
        saved: dict[str, bytes] = {}
        for path in (qa_path, ref_path):
            saved[path] = _read(qa / path)
            if receipts({path: saved[path]}) != (qualified[path],):
                raise PackError("Selected QA evidence changed after verification.")
        episode = Episode.model_validate_json(saved[ref_path])
        score = evaluate(case.spec, case.expected, episode)
        if not score.valid or score.reward != 1 or episode.trajectory_source != "reference":
            raise PackError("The curated reference has no verified full reward.")
        rows = tuple(Receipt.model_validate_json(line) for line in saved[qa_path].splitlines())
        local = {
            f"agent/tasks/{task_id}.json": pack.files[f"agent/tasks/{task_id}.json"],
            f"reviewer/tasks/{task_id}.json": _encode(
                Detail(
                    task=task,
                    spec=case.spec,
                    expected=case.expected,
                    reference=episode,
                    score=score,
                    qa=rows,
                )
            ),
        }
        content.update(local)
        bindings.append(_binding(task, pack.sha256, evaluator, local, content["qa-summary.json"]))
    return Evidence(
        pack.sha256,
        pack.manifest.config,
        verified.qa_revision,
        tuple(bindings),
        tuple(case.task for case in selection),
        pairs_for(selection),
        content,
    )


def _binding(
    task: Task, dataset_sha256: str, evaluator: str, content: dict[str, bytes], summary: bytes
) -> ReviewBinding:
    return ReviewBinding(
        task_id=task.task_id,
        task_sha256=digest(_encode(task)),
        pack_sha256=dataset_sha256,
        evaluator_sha256=evaluator,
        rubric_sha256=digest(rubric()),
        evidence_sha256=sha256_json(
            {row.path: row.sha256 for row in receipts({**content, "qa-summary.json": summary})}
        ),
    )


def prepare(evidence: Evidence, output: Path) -> None:
    _reject_alias(output.parent)
    _write_tree(
        output,
        {
            f"{binding.task_id}.json": _encode(ReviewRecord(binding=binding, assessment=None))
            for binding in evidence.bindings
        },
    )


def _assemble(
    evidence: Evidence, records: Path, approved: bool
) -> tuple[Manifest, dict[str, bytes]]:
    _reject_alias(records)
    _inventory(records, {f"{task.task_id}.json" for task in evidence.tasks})
    content = dict(evidence.content)
    samples = []
    for task, binding in zip(evidence.tasks, evidence.bindings, strict=True):
        raw = _read(records / f"{task.task_id}.json")
        json.loads(raw, object_pairs_hook=unique_json_keys)
        record = ReviewRecord.model_validate_json(raw)
        if record.binding.task_id != task.task_id:
            raise PackError("Review record task ID disagrees with its filename.")
        status = review_status(binding, record)
        if approved and status != "accepted":
            raise PackError(f"Approved procedural export blocked by Q14 status {status}.")
        samples.append(Sample(task=task, binding=binding, status=status))
        content[f"reviews/{task.task_id}.json"] = _encode(record)
    manifest = Manifest(
        dataset_sha256=evidence.dataset_sha256,
        config=evidence.config,
        qa_revision=evidence.qa_revision,
        draft=not approved,
        samples=tuple(samples),
        pairs=evidence.pairs,
        artifacts=receipts(content),
    )
    content["manifest.json"] = _encode(manifest)
    return manifest, content


def export(
    evidence: Evidence, records: Path, output: Path, *, approved: bool = False
) -> DashboardIndex:
    _reject_alias(output.parent)
    manifest, content = _assemble(evidence, records, approved)
    archive = make_archive(content)
    with TemporaryDirectory() as scratch:
        verify_archive(archive, content, Path(scratch))
    index = _index(manifest, content["manifest.json"], archive)
    _write_tree(output, {**content, ARCHIVE: archive, INDEX: _encode(index)})
    return index


def _index(manifest: Manifest, raw: bytes, archive: bytes) -> DashboardIndex:
    manifest_receipt, archive_receipt = receipts({ARCHIVE: archive, "manifest.json": raw})
    return DashboardIndex(release=manifest, archive=archive_receipt, manifest=manifest_receipt)


def verify_release(evidence: Evidence, root: Path) -> DashboardIndex:
    _reject_alias(root)
    declared = DashboardIndex.model_validate_json(_read(root / INDEX))
    manifest, content = _assemble(evidence, root / "reviews", not declared.release.draft)
    _inventory(root, set(content) | {INDEX, ARCHIVE})
    for path, raw in content.items():
        if _read(root / path) != raw:
            raise PackError(f"Release content differs from verified evidence at {path}.")
    archive = _read(root / ARCHIVE)
    with TemporaryDirectory() as scratch:
        verify_archive(archive, content, Path(scratch))
    index = _index(manifest, content["manifest.json"], archive)
    if _read(root / INDEX) != _encode(index):
        raise PackError("Release index disagrees with the independently verified archive.")
    return index


def verify_zip(path: Path, expected_sha256: str) -> Manifest:
    raw = _read(path)
    if digest(raw) != expected_sha256:
        raise PackError("Procedural reviewer ZIP SHA-256 mismatch.")
    with ZipFile(BytesIO(raw)) as archive:
        manifest_raw = archive.read("manifest.json")
        manifest = Manifest.model_validate_json(manifest_raw)
        pack = build(manifest.config)
        selected = _curate(pack.cases)
        allowed = {"VERIFY.md", "rubric.json", "qa-summary.json"}
        for case in selected:
            task_id = case.task.task_id
            allowed.update(
                (
                    f"agent/tasks/{task_id}.json",
                    f"reviewer/tasks/{task_id}.json",
                    f"reviews/{task_id}.json",
                )
            )
        if (
            len(manifest.artifacts) != len(allowed)
            or {row.path for row in manifest.artifacts} != allowed
            or len(archive.infolist()) != len(allowed) + 1
            or set(archive.namelist()) != allowed | {"manifest.json"}
            or manifest.dataset_sha256 != pack.sha256
            or manifest.pairs != pairs_for(selected)
            or tuple(sample.task for sample in manifest.samples) != tuple(c.task for c in selected)
            or archive.read("rubric.json") != rubric()
        ):
            raise PackError("Procedural reviewer ZIP differs from its curated scope.")
        content = {row.path: archive.read(row.path) for row in manifest.artifacts}
        if receipts(content) != manifest.artifacts:
            raise PackError("Procedural reviewer ZIP has invalid artifact hashes.")
    with TemporaryDirectory() as scratch:
        verify_archive(raw, {**content, "manifest.json": manifest_raw}, Path(scratch))
    evaluator = _evaluator_revision()
    for sample, case in zip(manifest.samples, selected, strict=True):
        task_id = case.task.task_id
        public = f"agent/tasks/{task_id}.json"
        review = f"reviewer/tasks/{task_id}.json"
        detail = Detail.model_validate_json(content[review])
        score = evaluate(case.spec, case.expected, detail.reference)
        record = ReviewRecord.model_validate_json(content[f"reviews/{task_id}.json"])
        binding = _binding(
            case.task,
            pack.sha256,
            evaluator,
            {path: content[path] for path in (public, review)},
            content["qa-summary.json"],
        )
        reference_path = f"episodes/{task_id}/reference.json"
        ref_receipt = receipts({reference_path: _encode(detail.reference)})[0]
        if (
            content[public] != pack.files[public]
            or detail.task != case.task
            or detail.spec != case.spec
            or detail.expected != case.expected
            or detail.reference.trajectory_source != "reference"
            or score != detail.score
            or score.reward != 1
            or tuple(row.check for row in detail.qa) != GATES
            or any(
                row.status != "passed"
                or (row.task_id, row.pack_sha256, row.spec_sha256)
                != (task_id, pack.sha256, case.task.spec_sha256)
                for row in detail.qa
            )
            or not all(
                ref_receipt in row.artifacts
                for row in detail.qa
                if row.check in ("Q01", "Q02", "Q03", "Q04", "Q09")
            )
            or record.binding.task_id != task_id
            or sample.binding != binding
            or sample.status != review_status(binding, record)
            or (not manifest.draft and sample.status != "accepted")
        ):
            raise PackError("Curated reference, QA receipts or review binding failed verification.")
    return manifest


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "export", "verify"):
        command = commands.add_parser(name)
        for field in ("dataset", "qa", "output"):
            command.add_argument(f"--{field}", type=Path, required=True)
        if name == "export":
            command.add_argument("--records", type=Path, required=True)
            command.add_argument("--approved", action="store_true")
    portable = commands.add_parser("verify-zip")
    portable.add_argument("--archive", type=Path, required=True)
    portable.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        if args.command == "verify-zip":
            report = verify_zip(args.archive, args.sha256)
            print(f"Verified {len(report.samples)} curated references and Q14 bindings.")
            return
        sources = (args.dataset, args.qa, getattr(args, "records", None))
        if any(args.output.resolve().is_relative_to(path.resolve()) for path in sources if path):
            raise PackError("Use a separate procedural reviewer directory.")
        evidence = load_evidence(args.dataset, args.qa)
        if args.command == "prepare":
            prepare(evidence, args.output)
            print(f"Prepared {len(evidence.tasks)} pending Q14 records.")
        else:
            result = (
                export(evidence, args.records, args.output, approved=args.approved)
                if args.command == "export"
                else verify_release(evidence, args.output)
            )
            print(f"{len(result.release.samples)} samples. ZIP SHA-256 {result.archive.sha256}.")
    except (OSError, ValueError, BadZipFile, KeyError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
