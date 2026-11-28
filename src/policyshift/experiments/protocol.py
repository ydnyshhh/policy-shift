"""Freeze approved-offline experiment definitions against verified local evidence."""

from hashlib import sha256
from importlib.resources import files
from json import loads
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from policyshift.actions import Identifier
from policyshift.core import (
    SCHEMA_VERSION,
    Contract,
    VersionedRecord,
    sha256_json,
    unique_json_keys,
)
from policyshift.dataset import (
    Dataset,
    Digest,
    InitialPackManifest,
    PackError,
    Selection,
    Size,
    _json_line,
    _read,
    _write_tree,
    verify_dataset,
)
from policyshift.department_report import Variant
from policyshift.qa import inspect_qa, task_manifests
from policyshift.qa_models import GATES, QASummary

type Commit = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{40}$")]
type Positive = Annotated[int, Field(gt=0)]


class PilotProtocol(VersionedRecord):
    protocol_id: Identifier
    dataset_sha256: Digest
    model_slots: Literal[3]
    repetitions: Literal[3]
    smoke_scenario: Identifier
    temperature: Literal[0]
    top_p: Literal[1]
    provider_seed: None
    max_input_tokens_per_call: Positive
    max_output_tokens_per_call: Positive
    request_timeout_seconds: Positive
    provider_retries: Literal[0]


class PilotTask(Contract):
    task_id: Digest
    pair_id: Digest
    selection: Selection
    variant: Variant
    action_schema_sha256: Digest
    initial_observation_sha256: Digest
    outcome_contract_sha256: Digest
    evaluator: Literal["department-report-oracle-1", "workflow-oracle-1"]
    action_cap: Positive
    consecutive_invalid_cap: Positive


class Assignment(Contract):
    assignment_id: Digest
    task_id: Digest
    model_slot: Positive
    repetition: Positive
    phase: Literal["smoke", "expansion"]


class FrozenPilot(VersionedRecord):
    protocol: PilotProtocol
    protocol_sha256: Digest
    release_id: Identifier
    source_commit: Commit
    runtime_source_sha256: Digest
    pilot_tooling_sha256: Digest
    qa_summary_sha256: Digest
    qa_receipts_passed: Size
    request_contract: Literal["public-turn-v1"] = "public-turn-v1"
    execution_rules: Literal["pilot-execution-v1"] = "pilot-execution-v1"
    tasks: tuple[PilotTask, ...]
    assignments: tuple[Assignment, ...]
    model_status: Literal["not_run"] = "not_run"
    model_bindings: None = None
    pricing_snapshot: None = None
    approved_spend_usd_micros: Literal[0] = 0
    review_status: Literal["review_pending"] = "review_pending"


def build_plan(
    protocol: PilotProtocol, pack: Dataset, qa: QASummary, source_commit: str
) -> FrozenPilot:
    manifest = pack.manifest
    if (
        not isinstance(manifest, InitialPackManifest)
        or pack.manifest_sha256 != protocol.dataset_sha256
        or manifest.task_count != 24
        or manifest.pair_count != 8
    ):
        raise PackError("The protocol requires the frozen 24-task dataset and eight pairs.")
    expected_receipts = manifest.task_count * len(GATES)
    if (
        qa.pack_sha256 != pack.manifest_sha256
        or qa.automated_status != "passed"
        or qa.counts.get("passed") != expected_receipts
        or qa.receipt_count != expected_receipts
    ):
        raise PackError("The frozen dataset requires every automated QA receipt to pass.")
    tasks = tuple(
        PilotTask(
            task_id=task.task_id,
            pair_id=task.pair_id,
            selection=task.selection,
            variant=task.variant,
            action_schema_sha256=task.action_schema_sha256,
            initial_observation_sha256=sha256(pack.files[task.initial_observation]).hexdigest(),
            outcome_contract_sha256=task.outcome_contract_sha256,
            evaluator="department-report-oracle-1"
            if task.tool_schema_version == "1.0"
            else "workflow-oracle-1",
            action_cap=task.max_actions,
            consecutive_invalid_cap=task.max_consecutive_invalid,
        )
        for task in task_manifests(pack)
    )
    smoke = tuple(task for task in tasks if task.selection.scenario == protocol.smoke_scenario)
    if len(smoke) != 3 or len({task.pair_id for task in smoke}) != 1:
        raise PackError("The smoke scenario must select exactly one complete matched triplet.")
    protocol_hash = sha256_json(protocol.model_dump(mode="json"))
    assignments = []
    for slot in range(1, protocol.model_slots + 1):
        for repetition in range(1, protocol.repetitions + 1):
            for task in tasks:
                identity = [protocol_hash, task.task_id, slot, repetition]
                assignments.append(
                    Assignment(
                        assignment_id=sha256_json(identity),
                        task_id=task.task_id,
                        model_slot=slot,
                        repetition=repetition,
                        phase="smoke" if slot == repetition == 1 and task in smoke else "expansion",
                    )
                )
    tooling = {
        file.name: sha256(file.read_bytes()).hexdigest()
        for file in files("policyshift.experiments").iterdir()
        if file.name.endswith(".py")
    }
    return FrozenPilot(
        schema_version=SCHEMA_VERSION,
        protocol=protocol,
        protocol_sha256=protocol_hash,
        release_id=manifest.release_id,
        source_commit=source_commit,
        runtime_source_sha256=qa.source_revision,
        pilot_tooling_sha256=sha256_json(tooling),
        qa_summary_sha256=sha256(_json_line(qa.model_dump(mode="json"))).hexdigest(),
        qa_receipts_passed=expected_receipts,
        tasks=tasks,
        assignments=tuple(assignments),
    )


def expected_plan(config: Path, dataset: Path, evidence: Path, source_commit: str) -> FrozenPilot:
    raw = _read(config)
    # The checked-in protocol is operator input. Reject ambiguous duplicate JSON keys.
    loads(raw, object_pairs_hook=unique_json_keys)
    protocol = PilotProtocol.model_validate_json(raw)
    pack = verify_dataset(dataset)
    qa, _ = inspect_qa(pack, evidence)
    return build_plan(protocol, pack, qa, source_commit)


def plan_files(plan: FrozenPilot) -> dict[str, bytes]:
    manifest = _json_line(plan.model_dump(mode="json"))
    return {
        "pilot.json": manifest,
        "SHA256SUMS": f"{sha256(manifest).hexdigest()}  pilot.json\n".encode("ascii"),
    }


def freeze(plan: FrozenPilot, directory: Path) -> None:
    _write_tree(directory, plan_files(plan))


def verify(plan: FrozenPilot, directory: Path) -> None:
    if directory.is_symlink() or directory.is_junction():
        raise PackError("A frozen pilot directory cannot be linked.")
    expected = plan_files(plan)
    if set(expected) != {file.name for file in directory.iterdir()} or any(
        _read(directory / name) != contents for name, contents in expected.items()
    ):
        raise PackError("Frozen pilot files disagree with the configured protocol and evidence.")
