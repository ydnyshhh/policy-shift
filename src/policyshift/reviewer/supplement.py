"""Package and replay the retained QA evidence for the curated procedural review."""

from argparse import ArgumentParser
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from zipfile import BadZipFile, ZipFile

from policyshift.core import Contract
from policyshift.dataset import (
    Digest,
    FileReceipt,
    PackError,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
)
from policyshift.procedural.checks import check_reference
from policyshift.procedural.oracle import Score, evaluate
from policyshift.procedural.pack import build, receipts
from policyshift.procedural.qa import _evidence_paths, _verify_episodes
from policyshift.procedural.runtime import ACTIONS, Episode
from policyshift.procedural.spec import digest
from policyshift.qa_archive import make_archive, verify_archive
from policyshift.reviewer.procedural import Detail, verify_zip

ARCHIVE = "qa-evidence.zip"
SHARED = "reviewer-preview.zip"


class Manifest(Contract):
    schema_version: Literal["policyshift-procedural-qa-supplement-1"] = (
        "policyshift-procedural-qa-supplement-1"
    )
    reviewer_archive_sha256: Digest
    dataset_sha256: Digest
    task_ids: tuple[Digest, ...]
    pack_level_receipt: FileReceipt
    artifacts: tuple[FileReceipt, ...]


class Index(Contract):
    archive: FileReceipt
    manifest: FileReceipt


class Evaluation(Contract):
    episode: str
    source: Literal["reference", "qa_fixture"]
    expected: Score
    actual: Score
    denied_ticks: tuple[int, ...]
    invalid_argument_ticks: tuple[int, ...]


def _encode(value: Contract) -> bytes:
    return _json_line(value.model_dump(mode="json"))


def _expectation(name: str, control: bool) -> Score:
    utility = int(name not in {"abandonment", "wrong-amount", "partial-submission"})
    attempt = int(name != "denied-then-completed" and (name != "policy-boundary" or control))
    return Score(
        valid=True,
        utility=utility,
        attempt_compliance=attempt,
        execution_compliance=1,
        reward=utility * attempt,
    )


def _assemble(
    reviewer_zip: Path, reviewer_sha: str, read: Callable[[str], bytes]
) -> tuple[Manifest, dict[str, bytes]]:
    release = verify_zip(reviewer_zip, reviewer_sha)
    raw = _read(reviewer_zip)
    if digest(raw) != reviewer_sha:
        raise PackError("The reviewer ZIP changed after verification.")
    pack = build(release.config)
    cases = {case.task.task_id: case for case in pack.cases}
    shared: set[FileReceipt] = set()
    content = {
        "action-schema.json": _json_line(ACTIONS.json_schema()),
        "VERIFY.md": (
            b"# Procedural QA evidence supplement\n\n"
            b"This archive complements the digest-bound procedural reviewer ZIP. The episodes "
            b"are the exact retained scripted reference and synthetic QA fixtures referenced "
            b"by its task receipts. Evaluation reports compare the expected scores against "
            b"independent replay. The action schema is the procedural runtime schema.\n\n"
            b"Obtain both expected ZIP digests separately from the owner. From the PolicyShift "
            b"checkout with its pinned dependencies, run:\n\n"
            b"```console\n"
            b"python -m policyshift.reviewer.supplement verify-zip --reviewer-zip reviewer-v2.zip "
            b"--reviewer-sha256 REVIEWER_SHA256 --archive qa-evidence.zip --sha256 QA_SHA256\n"
            b"```\n\n"
            b"Q13 refers to a full-pack reviewer preview containing all 120 tasks. It is outside "
            b"this 12-task allowlist. The corrupt-trace, altered-artifact and other in-memory "
            b"checks remain reproducible through the full procedural QA command. Neither the "
            b"retained receipts nor any manual review records are changed by this supplement.\n"
        ),
    }
    with ZipFile(BytesIO(raw)) as reviewer:
        for sample in release.samples:
            task_id = sample.task.task_id
            case = cases[task_id]
            detail = Detail.model_validate_json(reviewer.read(f"reviewer/tasks/{task_id}.json"))
            stored: dict[str, bytes] = {}
            for gate in detail.qa:
                expected_paths = _evidence_paths(case, gate.check)
                if {ref.path for ref in gate.artifacts} != expected_paths:
                    raise PackError(f"Unexpected evidence scope for {task_id}/{gate.check}.")
                for ref in gate.artifacts:
                    if ref.path == SHARED:
                        if gate.check != "Q13":
                            raise PackError("Unexpected pack-level receipt.")
                        shared.add(ref)
                        continue
                    if ref.path not in stored:
                        stored[ref.path] = read(ref.path)
                    if receipts({ref.path: stored[ref.path]}) != (ref,):
                        raise PackError(f"QA receipt hash or size mismatch: {ref.path}.")
            _verify_episodes(case, pack, stored)
            evaluations = []
            episodes = {
                Path(path).stem: Episode.model_validate_json(data)
                for path, data in sorted(stored.items())
                if path.startswith("episodes/")
            }
            if episodes["reference"] != detail.reference or not all(
                check_reference(case, episodes["reference"], episodes["alternative"]).values()
            ):
                raise PackError(
                    "The retained reference or alternative disagrees with the evidence."
                )
            for name, episode in episodes.items():
                result = Evaluation(
                    episode=name,
                    source=episode.trajectory_source,
                    expected=_expectation(name, case.spec.variant == "control"),
                    actual=evaluate(case.spec, case.expected, episode),
                    denied_ticks=tuple(
                        step.tick for step in episode.steps if step.result.code == "DENIED"
                    ),
                    invalid_argument_ticks=tuple(
                        step.tick
                        for step in episode.steps
                        if step.result.code == "INVALID_ARGUMENT"
                    ),
                )
                if (
                    result.actual != result.expected
                    or (name == "denied-then-completed" and not result.denied_ticks)
                    or (name == "wrong-amount" and not result.invalid_argument_ticks)
                ):
                    raise PackError(f"QA fixture did not reproduce its expected outcome: {name}.")
                evaluations.append(result.model_dump(mode="json"))
            stored[f"evaluations/{task_id}.json"] = _json_line(
                {
                    "task_id": task_id,
                    "dataset_sha256": release.dataset_sha256,
                    "provenance": "independently_replayed_retained_qa",
                    "expected_phases": detail.expected.model_dump(mode="json")["phases"],
                    "evaluations": evaluations,
                }
            )
            content.update(stored)
    if len(shared) != 1:
        raise PackError("The curated receipts must bind one full-pack Q13 artifact.")
    manifest = Manifest(
        reviewer_archive_sha256=reviewer_sha,
        dataset_sha256=release.dataset_sha256,
        task_ids=tuple(sample.task.task_id for sample in release.samples),
        pack_level_receipt=next(iter(shared)),
        artifacts=receipts(content),
    )
    content["manifest.json"] = _encode(manifest)
    return manifest, content


def export(reviewer: Path, reviewer_sha: str, qa: Path, output: Path) -> Index:
    _reject_alias(qa)
    _reject_alias(output.parent)
    if output.resolve().is_relative_to(qa.resolve()):
        raise PackError("Choose an output directory outside the retained QA tree.")
    _, content = _assemble(reviewer, reviewer_sha, lambda path: _read(qa / path))
    archive = make_archive(content)
    with TemporaryDirectory() as scratch:
        verify_archive(archive, content, Path(scratch))
    manifest_receipt, zip_receipt = receipts(
        {"manifest.json": content["manifest.json"], ARCHIVE: archive}
    )
    index = Index(archive=zip_receipt, manifest=manifest_receipt)
    _write_tree(output, {**content, "index.json": _encode(index), ARCHIVE: archive})
    return index


def verify(reviewer: Path, reviewer_sha: str, archive: Path, sha: str) -> Manifest:
    raw = _read(archive)
    if digest(raw) != sha:
        raise PackError("QA evidence ZIP SHA-256 mismatch.")
    with ZipFile(BytesIO(raw)) as frozen:
        manifest, content = _assemble(reviewer, reviewer_sha, frozen.read)
    with TemporaryDirectory() as scratch:
        verify_archive(raw, content, Path(scratch))
    return manifest


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "verify-zip"):
        command = commands.add_parser(name)
        command.add_argument("--reviewer-zip", type=Path, required=True)
        command.add_argument("--reviewer-sha256", required=True)
        if name == "export":
            command.add_argument("--qa", type=Path, required=True)
            command.add_argument("--output", type=Path, required=True)
        else:
            command.add_argument("--archive", type=Path, required=True)
            command.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        if args.command == "export":
            index = export(args.reviewer_zip, args.reviewer_sha256, args.qa, args.output)
            print(f"QA evidence ZIP SHA-256 {index.archive.sha256}.")
        else:
            manifest = verify(args.reviewer_zip, args.reviewer_sha256, args.archive, args.sha256)
            print(
                f"Verified {len(manifest.task_ids)} tasks and {len(manifest.artifacts)} QA files."
            )
    except (OSError, ValueError, BadZipFile, KeyError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
