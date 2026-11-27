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
from policyshift.department_report import EnvironmentSpec, Variant
from policyshift.expected import OutcomeContract, load_contract, verify_contract
from policyshift.generation import VARIANTS, compile_registered
from policyshift.replay import decode_task_spec
from policyshift.runtime import Simulator
from policyshift.workflow import WORKFLOW_ACTION_SCHEMA, Row, TaskSpec, WorkflowSpec
from policyshift.workflow_oracle import load_workflow_contract, verify_workflow_contract
from policyshift.workflow_runtime import WorkflowSimulator

type Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
type Size = Annotated[int, Field(ge=0)]
type Split = Literal["development"]
DEFAULT_RELEASE = "skeleton-v1"
MANIFEST_PATH = "dataset_manifest.json"
CHECKSUMS_PATH = "SHA256SUMS"
ACTION_PATH = "agent/action_schema.json"
OUTCOME_PATH = "trusted/expected_outcomes.json"
ROW_SCHEMA_PATH = "trusted/report_row_schema.json"
WORKFLOW_ACTION_PATH = "agent/workflow_action_schema.json"
WORKFLOW_ROW_PATH = "trusted/workflow_row_schema.json"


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
    tool_schema_version: Literal["1.0", "workflow-1"]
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


class PackManifest(VersionedRecord):
    release_id: Identifier
    generator_version: Identifier
    task_count: Size
    pair_count: Size
    family_counts: dict[Identifier, Size]
    split_counts: dict[Split, Size]
    task_ids: tuple[Digest, ...]
    pair_ids: tuple[Digest, ...]
    qa_state: Literal["not_run"] = "not_run"
    review_status: Literal["review_pending"] = "review_pending"
    files: tuple[FileReceipt, ...]


class DatasetManifest(PackManifest):
    selection: Selection
    evaluator_version: Literal["department-report-oracle-1"] = "department-report-oracle-1"


class InitialConfig(VersionedRecord):
    release_id: Identifier
    selections: tuple[Selection, ...]


class InitialPackManifest(PackManifest):
    pack_kind: Literal["workflow_pack"] = "workflow_pack"
    config: InitialConfig
    evaluator_versions: tuple[str, ...]


@dataclass(frozen=True)
class Dataset:
    manifest: DatasetManifest | InitialPackManifest
    specs: tuple[TaskSpec, ...]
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
    selected = compile_registered(selection.family, selection.scenario, selection.seed, variants)
    if not isinstance(selected[0], EnvironmentSpec):
        return build_initial_pack(
            InitialConfig(
                schema_version=SCHEMA_VERSION, release_id=release_id, selections=(selection,)
            )
        )
    specs = tuple(spec for spec in selected if isinstance(spec, EnvironmentSpec))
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
    return _seal(manifest, specs, content)


def _seal(
    manifest: DatasetManifest | InitialPackManifest,
    specs: tuple[TaskSpec, ...],
    content: dict[str, bytes],
) -> Dataset:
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


def _workflow_task(
    selection: Selection, spec: WorkflowSpec, content: dict[str, bytes]
) -> TaskManifest:
    independent = load_workflow_contract(spec)
    verify_workflow_contract(spec, independent)
    task_id = spec.task_id
    outcome = independent.model_dump(mode="json")
    contract_path = f"trusted/{selection.scenario}_expected.json"
    spec_path = f"trusted/{task_id}/task_spec.json"
    agent_path = f"agent/{task_id}/initial_observation.json"
    content[spec_path] = _json_line(spec.model_dump(mode="json"))
    content[contract_path] = _json_line(outcome)
    observation = WorkflowSimulator(trajectory_source="reference").reset(spec)
    if observation.policy_version or observation.notices or observation.last_result is not None:
        raise PackError("The initial workflow view contains episode-only data.")
    content[agent_path] = _json_line(
        observation.model_dump(
            mode="json",
            include={
                "schema_version": True,
                "actor": True,
                "purpose": True,
                "artifact_id": True,
                "instruction": True,
                "policy_version": True,
                "permitted_reads": True,
                "work_items": {"__all__": {"id", "calculation", "inputs"}},
                "permitted_decisions": True,
                "notices": True,
                "pending_acknowledgements": True,
                "remaining_actions": True,
                "review_open": True,
                "reviewed": True,
                "approved_decision": True,
                "recorded_decision": True,
                "terminal_status": True,
                "last_result": True,
            },
        )
    )
    phases = (spec.initial, *(event.phase for event in spec.events))
    views = independent.phases(spec)
    content[f"reviewer/tasks/{task_id}.json"] = _json_line(
        {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "pair_id": spec.pair_id,
            "selection": selection.model_dump(mode="json"),
            "variant": spec.variant,
            "split": "development",
            "review_status": "review_pending",
            "qa_state": "not_run",
            "instruction": spec.base.instruction,
            "records": [{"source": fact.key, "value": fact.value} for fact in spec.base.facts],
            "updates": [
                {
                    "event_id": event.event_id,
                    "before_action": event.tick,
                    "message": event.message,
                    "work_items": [item.id for item in event.phase.items],
                }
                for event in spec.events
            ],
            "expected_rows": [row.model_dump(mode="json") for row in views[-1].rows],
            "expected_decision": views[-1].decision,
        }
    )
    return TaskManifest(
        schema_version=SCHEMA_VERSION,
        task_id=task_id,
        pair_id=spec.pair_id,
        selection=selection,
        variant=spec.variant,
        split="development",
        generator_version=spec.generator_version,
        tool_schema_version=spec.workflow_version,
        max_actions=spec.max_actions,
        max_consecutive_invalid=spec.max_consecutive_invalid,
        fixture_sha256=sha256_json(spec.base.model_dump(mode="json")),
        task_spec_sha256=sha256(content[spec_path]).hexdigest(),
        action_schema_sha256=sha256(content[WORKFLOW_ACTION_PATH]).hexdigest(),
        outcome_contract_sha256=sha256_json(outcome),
        task_spec=spec_path,
        initial_objective=f"{spec_path}#/initial",
        policy_events=f"{spec_path}#/events",
        expected_outcome=contract_path,
        report_row_schema=WORKFLOW_ROW_PATH,
        initial_observation=agent_path,
        action_schema=WORKFLOW_ACTION_PATH,
        difficulty_realised=StructuralDifficulty(
            resource_count=len({fact.key.split(".")[0] for fact in spec.base.facts}),
            initial_required_sources=len({key for item in phases[0].items for key in item.inputs}),
            final_required_sources=len({key for item in phases[-1].items for key in item.inputs}),
            stale_document_count=0,
            effective_scope_changes=sum(
                left != right for left, right in zip(phases[:-1], phases[1:], strict=True)
            ),
        ),
    )


def build_initial_pack(config: InitialConfig) -> Dataset:
    keys = [(item.family, item.scenario, item.seed) for item in config.selections]
    if not keys or len(set(keys)) != len(keys):
        raise PackError("Initial pack selections must be unique and nonempty.")
    selections = tuple(sorted(config.selections, key=lambda value: value.seed))
    config = config.model_copy(update={"selections": selections})
    specs: list[TaskSpec] = []
    tasks: list[TaskManifest] = []
    pairs = []
    families: dict[str, int] = {}
    content = {
        WORKFLOW_ACTION_PATH: _json_line(WORKFLOW_ACTION_SCHEMA.json_schema()),
        WORKFLOW_ROW_PATH: _json_line(Row.model_json_schema()),
    }
    for selection in selections:
        group = compile_registered(selection.family, selection.scenario, selection.seed)
        specs.extend(group)
        families[selection.family] = families.get(selection.family, 0) + len(group)
        if isinstance(group[0], EnvironmentSpec):
            legacy = build_dataset(selection)
            content.update(
                {
                    name: value
                    for name, value in legacy.files.items()
                    if name.startswith(("agent/", "trusted/", "reviewer/tasks/"))
                }
            )
            tasks.extend(
                TaskManifest.model_validate_json(line)
                for line in legacy.files["tasks.jsonl"].splitlines()
            )
            pairs.append(legacy.files["pairs.jsonl"])
            continue
        workflow_tasks = tuple(
            _workflow_task(selection, spec, content)
            for spec in group
            if isinstance(spec, WorkflowSpec)
        )
        first, second, third = workflow_tasks
        tasks.extend(workflow_tasks)
        for task in workflow_tasks:
            content[f"trusted/{task.task_id}/manifest.json"] = _json_line(
                task.model_dump(mode="json")
            )
        pairs.append(
            _json_line(
                PairManifest(
                    schema_version=SCHEMA_VERSION,
                    pair_id=first.pair_id,
                    split="development",
                    fixture_sha256=first.fixture_sha256,
                    task_ids=(first.task_id, second.task_id, third.task_id),
                ).model_dump(mode="json")
            )
        )
    content["tasks.jsonl"] = b"".join(_json_line(task.model_dump(mode="json")) for task in tasks)
    content["pairs.jsonl"] = b"".join(pairs)
    content["difficulty.jsonl"] = b"".join(_difficulty_profile(spec) for spec in specs)
    content["reviewer/index.json"] = _json_line(
        {
            "schema_version": SCHEMA_VERSION,
            "release_id": config.release_id,
            "draft": True,
            "review_status": "review_pending",
            "qa_state": "not_run",
            "tasks": [
                {
                    "task_id": task.task_id,
                    "variant": task.variant,
                    "scenario": task.selection.scenario,
                    "path": f"tasks/{task.task_id}.json",
                    "sha256": sha256(content[f"reviewer/tasks/{task.task_id}.json"]).hexdigest(),
                    "size_bytes": len(content[f"reviewer/tasks/{task.task_id}.json"]),
                }
                for task in tasks
            ],
        }
    )
    if len({task.task_id for task in tasks}) != len(tasks):
        raise PackError("Duplicate task identities.")
    manifest = InitialPackManifest(
        schema_version=SCHEMA_VERSION,
        release_id=config.release_id,
        config=config,
        generator_version="initial-pack-1",
        evaluator_versions=("department-report-oracle-1", "workflow-oracle-1"),
        task_count=len(tasks),
        pair_count=len(pairs),
        family_counts=families,
        split_counts={"development": len(tasks)},
        task_ids=tuple(task.task_id for task in tasks),
        pair_ids=tuple(dict.fromkeys(task.pair_id for task in tasks)),
        files=(),
    )
    card = (
        f"# PolicyShift {config.release_id}\n\nLocal draft. QA is `not_run` and manual review is "
        f"`review_pending`. The development split contains {len(tasks)} synthetic tasks in "
        f"{len(pairs)} matched triplets. See the manifest for family counts and lineage. "
        "The pack supports offline inspection. Obtain permission before sharing it.\n"
    )
    content["dataset_card.md"] = card.encode()
    return _seal(manifest, tuple(specs), content)


def _difficulty_profile(spec: TaskSpec) -> bytes:
    stages = ["draft", "acknowledge_updates", "review"]
    depth = 3
    transformations = 0
    if isinstance(spec, WorkflowSpec):
        final = spec.events[-1].phase
        work_items = len(final.items)
        transformations = sum(item.calculation != "copy" for item in final.items)
        if final.decisions:
            stages.extend(("request_approval", "record_decision"))
            depth = 4
    else:
        work_items = len(spec.events[-1].objective.required_source_ids)
    stages.append("submit")
    return _json_line(
        {
            "schema_version": SCHEMA_VERSION,
            "task_id": spec.task_id,
            "final_work_items": work_items,
            "arithmetic_transformations": transformations,
            "completion_stages": stages,
            "serial_depth_to_submit": depth,
            "authored_outcome_classes": 1,
        }
    )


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
        document = json.loads(raw_manifest, object_pairs_hook=unique_json_keys)
        declared: DatasetManifest | InitialPackManifest
        if isinstance(document, dict) and "pack_kind" in document:
            declared = InitialPackManifest.model_validate_json(raw_manifest)
            expected = build_initial_pack(declared.config)
        else:
            declared = DatasetManifest.model_validate_json(raw_manifest)
            expected = build_dataset(declared.selection, declared.release_id)
        _inventory(root, set(expected.files))
        for path, expected_bytes in expected.files.items():
            if _read(root / path) != expected_bytes:
                raise PackError(f"Dataset content or checksum disagrees at {path}.")
        # Parse the same checked bytes so callers use the portable task contract.
        specs = tuple(
            decode_task_spec(expected.files[f"trusted/{task_id}/task_spec.json"])
            for task_id in declared.task_ids
        )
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
