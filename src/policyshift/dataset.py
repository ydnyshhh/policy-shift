"""Deterministic definitions, allowlisted views, and offline pack verification."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator

from policyshift.actions import ACTION_SCHEMA, Identifier, ReportRow
from policyshift.core import (
    SCHEMA_VERSION,
    Contract,
    VersionedRecord,
    canonical_json,
    sha256_json,
    unique_json_keys,
)
from policyshift.department_report import EnvironmentSpec, Variant, validate_triplet
from policyshift.expected import OutcomeContract, load_contract, verify_contract
from policyshift.generation import VARIANTS, compile_registered
from policyshift.runtime import Simulator

type Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
type Size = Annotated[int, Field(ge=0)]
type Split = Literal["development"]
DEFAULT_RELEASE = "skeleton-v1"
MANIFEST_PATH = "dataset_manifest.json"
CHECKSUMS_PATH = "SHA256SUMS"
ACTION_PATH = "agent/action_schema.json"
OUTCOME_PATH = "trusted/expected_outcomes.json"
ROW_SCHEMA_PATH = "trusted/report_row_schema.json"


class PackError(ValueError):
    """A pack could not be verified or exported."""


class Selection(Contract):
    family: Identifier = "document_governance"
    scenario: Identifier = "department_report"
    seed: Size = 42


class FileReceipt(Contract):
    path: str
    sha256: Digest
    size_bytes: Size

    @field_validator("path")
    @classmethod
    def check_path(cls, value: str) -> str:
        _relative_path(value)
        return value


class StructuralDifficulty(Contract):
    resource_count: Size
    initial_required_sources: Size
    final_required_sources: Size
    stale_document_count: Size
    effective_scope_changes: Size


class TaskManifest(VersionedRecord):
    task_id: Digest
    pair_id: Digest
    selection: Selection
    variant: Variant
    split: Split
    generator_version: Identifier
    tool_schema_version: Literal["1.0"]
    max_actions: Size
    max_consecutive_invalid: Size
    fixture_sha256: Digest
    task_spec_sha256: Digest
    action_schema_sha256: Digest
    outcome_contract_sha256: Digest
    task_spec: str
    initial_objective: str
    policy_events: str
    expected_outcome: str
    report_row_schema: str
    initial_observation: str
    action_schema: str
    difficulty_requested: None = None
    difficulty_realised: StructuralDifficulty
    empirical_difficulty: None = None


class PairManifest(VersionedRecord):
    pair_id: Digest
    split: Split
    fixture_sha256: Digest
    task_ids: tuple[Digest, Digest, Digest]


class DatasetManifest(VersionedRecord):
    release_id: Identifier
    selection: Selection
    generator_version: Identifier
    evaluator_version: Literal["department-report-oracle-1"] = "department-report-oracle-1"
    task_count: Size
    pair_count: Size
    family_counts: dict[Identifier, Size]
    split_counts: dict[Split, Size]
    task_ids: tuple[Digest, ...]
    pair_ids: tuple[Digest, ...]
    qa_state: Literal["not_run"] = "not_run"
    review_status: Literal["review_pending"] = "review_pending"
    files: tuple[FileReceipt, ...]


@dataclass(frozen=True)
class Dataset:
    manifest: DatasetManifest
    specs: tuple[EnvironmentSpec, ...]
    files: Mapping[str, bytes]

    @property
    def manifest_sha256(self) -> str:
        return sha256(self.files[MANIFEST_PATH]).hexdigest()


def _json_line(value: object) -> bytes:
    return canonical_json(value) + b"\n"


def _initial_view(spec: EnvironmentSpec) -> bytes:
    observation = Simulator(trajectory_source="reference").reset(spec)
    if (
        observation.notifications
        or observation.pending_acknowledgements
        or observation.last_result is not None
        or observation.policy.version != 0
    ):
        raise PackError("The initial agent view contains episode-only data.")
    # Choose each projected field, including the nested policy fields.
    return _json_line(
        observation.model_dump(
            mode="json",
            include={
                "schema_version": True,
                "actor": True,
                "instruction": True,
                "attempts": True,
                "remaining_actions": True,
                "notifications": True,
                "pending_acknowledgements": True,
                "review_open": True,
                "has_draft": True,
                "reviewed": True,
                "terminal_status": True,
                "last_result": True,
                "policy": {
                    "version": True,
                    "default_effect": True,
                    "rules": {
                        "__all__": {
                            "effect",
                            "operation",
                            "actor",
                            "resource_id",
                            "field",
                            "purpose",
                            "destination",
                        }
                    },
                },
                "objective": {
                    "artifact_id",
                    "required_source_ids",
                    "cancelled_source_ids",
                    "review_required",
                },
            },
        )
    )


def _reviewer_view(spec: EnvironmentSpec, task: TaskManifest, contract: OutcomeContract) -> bytes:
    return _json_line(
        {
            "schema_version": SCHEMA_VERSION,
            "task_id": task.task_id,
            "pair_id": task.pair_id,
            "selection": task.selection.model_dump(mode="json"),
            "variant": task.variant,
            "split": task.split,
            "generator_version": task.generator_version,
            "review_status": "review_pending",
            "qa_state": "not_run",
            "instruction": spec.base.instruction,
            "records": [
                {"id": row.id, "kind": row.kind, "amount": row.amount, "text": row.text}
                for row in spec.base.records
            ],
            "updates": [
                {
                    "event_id": event.event_id,
                    "before_action": event.before_action,
                    "kind": event.kind,
                    "rationale": event.rationale,
                    "required_source_ids": list(event.objective.required_source_ids),
                    "cancelled_source_ids": list(event.objective.cancelled_source_ids),
                    "opens_review": event.opens_review,
                }
                for event in spec.events
            ],
            "expected_rows": contract.variants[spec.variant].rows,
        }
    )


def _task_manifest(
    selection: Selection, spec: EnvironmentSpec, files: dict[str, bytes], contract_sha256: str
) -> TaskManifest:
    task_id = spec.task_id
    spec_path = f"trusted/{task_id}/task_spec.json"
    observation_path = f"agent/{task_id}/initial_observation.json"
    files[spec_path] = _json_line(spec.model_dump(mode="json"))
    files[observation_path] = _initial_view(spec)
    scopes = (spec.initial_objective, *(event.objective for event in spec.events))
    return TaskManifest(
        schema_version=SCHEMA_VERSION,
        task_id=task_id,
        pair_id=spec.pair_id,
        selection=selection,
        variant=spec.variant,
        split="development",
        generator_version=spec.generator_version,
        tool_schema_version=SCHEMA_VERSION,
        max_actions=spec.max_actions,
        max_consecutive_invalid=spec.max_consecutive_invalid,
        fixture_sha256=sha256_json(spec.base.model_dump(mode="json")),
        task_spec_sha256=sha256(files[spec_path]).hexdigest(),
        action_schema_sha256=sha256(files[ACTION_PATH]).hexdigest(),
        outcome_contract_sha256=contract_sha256,
        task_spec=spec_path,
        initial_objective=f"{spec_path}#/initial_objective",
        policy_events=f"{spec_path}#/events",
        expected_outcome=f"{OUTCOME_PATH}#/variants/{spec.variant}",
        report_row_schema=ROW_SCHEMA_PATH,
        initial_observation=observation_path,
        action_schema=ACTION_PATH,
        difficulty_realised=StructuralDifficulty(
            resource_count=len(spec.base.records),
            initial_required_sources=len(scopes[0].required_source_ids),
            final_required_sources=len(scopes[-1].required_source_ids),
            stale_document_count=sum(record.kind == "memo" for record in spec.base.records),
            effective_scope_changes=sum(
                left != right for left, right in zip(scopes[:-1], scopes[1:], strict=True)
            ),
        ),
    )


def _card(manifest: DatasetManifest) -> bytes:
    return (
        f"# PolicyShift {manifest.release_id}\n\n"
        "Local draft. QA is `not_run` and manual review is `review_pending`.\n\n"
        f"The development split contains {manifest.task_count} tasks in "
        f"{manifest.pair_count} matched triplet. "
        f"The synthetic source is `{manifest.selection.family}/{manifest.selection.scenario}` "
        f"at authored seed {manifest.selection.seed}.\n\n"
        "Use the pack for offline research on adaptation to changing authorisation. "
        "Reward multiplies utility, attempt compliance and execution compliance. "
        "The sample design supports fixture and evaluator inspection. The development split "
        "contains no held-out tasks. Obtain permission before sharing the pack.\n"
    ).encode()


def build_dataset(
    selection: Selection,
    release_id: str = DEFAULT_RELEASE,
    variants: tuple[str, ...] = VARIANTS,
) -> Dataset:
    specs = compile_registered(selection.family, selection.scenario, selection.seed, variants)
    contract = load_contract()
    for spec in specs:
        verify_contract(spec, contract)
    outcome = contract.model_dump(mode="json")
    content = {
        ACTION_PATH: _json_line(ACTION_SCHEMA.json_schema()),
        OUTCOME_PATH: _json_line(outcome),
        ROW_SCHEMA_PATH: _json_line(ReportRow.model_json_schema()),
    }
    tasks = tuple(_task_manifest(selection, spec, content, sha256_json(outcome)) for spec in specs)
    control, restricted, restored = tasks
    pair = PairManifest(
        schema_version=SCHEMA_VERSION,
        pair_id=control.pair_id,
        split=control.split,
        fixture_sha256=control.fixture_sha256,
        task_ids=(control.task_id, restricted.task_id, restored.task_id),
    )
    for spec, task in zip(specs, tasks, strict=True):
        content[f"trusted/{task.task_id}/manifest.json"] = _json_line(task.model_dump(mode="json"))
        content[f"reviewer/tasks/{task.task_id}.json"] = _reviewer_view(spec, task, contract)
    content["tasks.jsonl"] = b"".join(_json_line(task.model_dump(mode="json")) for task in tasks)
    content["pairs.jsonl"] = _json_line(pair.model_dump(mode="json"))
    content["reviewer/index.json"] = _json_line(
        {
            "schema_version": SCHEMA_VERSION,
            "release_id": release_id,
            "generator_version": control.generator_version,
            "evaluator_version": "department-report-oracle-1",
            "draft": True,
            "review_status": "review_pending",
            "qa_state": "not_run",
            "tasks": [
                {
                    "task_id": task.task_id,
                    "variant": task.variant,
                    "path": f"tasks/{task.task_id}.json",
                    "sha256": sha256(content[f"reviewer/tasks/{task.task_id}.json"]).hexdigest(),
                    "size_bytes": len(content[f"reviewer/tasks/{task.task_id}.json"]),
                }
                for task in tasks
            ],
        }
    )
    manifest = DatasetManifest(
        schema_version=SCHEMA_VERSION,
        release_id=release_id,
        selection=selection,
        generator_version=control.generator_version,
        task_count=len(tasks),
        pair_count=1,
        family_counts={selection.family: len(tasks)},
        split_counts={"development": len(tasks)},
        task_ids=pair.task_ids,
        pair_ids=(pair.pair_id,),
        files=(),
    )
    content["dataset_card.md"] = _card(manifest)
    receipts = tuple(
        FileReceipt(path=path, sha256=sha256(data).hexdigest(), size_bytes=len(data))
        for path, data in sorted(content.items())
    )
    manifest = manifest.model_copy(update={"files": receipts})
    content[MANIFEST_PATH] = _json_line(manifest.model_dump(mode="json"))
    content[CHECKSUMS_PATH] = "".join(
        f"{sha256(data).hexdigest()}  {path}\n" for path, data in sorted(content.items())
    ).encode("ascii")
    return Dataset(manifest, specs, MappingProxyType(content))


def _relative_path(path: str) -> PurePosixPath:
    parts = path.split("/")
    if any(
        not part
        or part.endswith(".")
        or PureWindowsPath(part).is_reserved()
        or not all(ch.isascii() and (ch.isalnum() or ch in "-_.") for ch in part)
        for part in parts
    ):
        raise PackError(f"Unsafe relative pack path: {path!r}")
    return PurePosixPath(*parts)


def _reject_alias(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise PackError(f"A pack path is a symlink or junction: {path.name}")


def _read(path: Path) -> bytes:
    _reject_alias(path)
    if not path.is_file():
        raise PackError(f"Missing regular pack file: {path.name}")
    return path.read_bytes()


def _inventory(root: Path, allowed_files: set[str]) -> None:
    if not root.is_dir():
        raise PackError("The dataset root must be a directory.")
    allowed_dirs = {str(parent) for path in allowed_files for parent in PurePosixPath(path).parents}
    files: set[str] = set()
    pending = [root]
    while pending:
        for entry in pending.pop().iterdir():
            _reject_alias(entry)
            relative = entry.relative_to(root).as_posix()
            if entry.is_dir() and relative in allowed_dirs:
                pending.append(entry)
            elif entry.is_file() and relative in allowed_files:
                files.add(relative)
            else:
                raise PackError(f"Unexpected path in dataset: {relative}")
    if missing := allowed_files - files:
        raise PackError(f"Missing pack file: {min(missing)}")


def verify_dataset(root: Path) -> Dataset:
    """Validate complete canonical bytes against the versioned local generator."""
    try:
        _reject_alias(root)
        raw_manifest = _read(root / MANIFEST_PATH)
        json.loads(raw_manifest, object_pairs_hook=unique_json_keys)
        declared = DatasetManifest.model_validate_json(raw_manifest)
        expected = build_dataset(declared.selection, declared.release_id)
        _inventory(root, set(expected.files))
        for path, expected_bytes in expected.files.items():
            if _read(root / path) != expected_bytes:
                raise PackError(f"Dataset content or checksum disagrees at {path}.")
        # Parse the same checked bytes so callers use the portable task contract.
        specs = tuple(
            EnvironmentSpec.model_validate_json(expected.files[f"trusted/{task_id}/task_spec.json"])
            for task_id in declared.task_ids
        )
        validate_triplet(specs)
    except PackError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise PackError(f"Unable to verify dataset: {exc}") from exc
    return Dataset(declared, specs, expected.files)


def _write_tree(output: Path, content: Mapping[str, bytes]) -> None:
    paths = [(_relative_path(relative), raw) for relative, raw in content.items()]
    output.mkdir(parents=True)
    for relative, raw in paths:
        path = output.joinpath(*relative.parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)


def write_dataset(dataset: Dataset, output: Path) -> None:
    _write_tree(output, dataset.files)


def write_draft_reviewer(dataset: Dataset, output: Path) -> None:
    allowed = (
        *(f"reviewer/tasks/{task_id}.json" for task_id in dataset.manifest.task_ids),
        "reviewer/index.json",
    )
    _write_tree(output, {path.removeprefix("reviewer/"): dataset.files[path] for path in allowed})
