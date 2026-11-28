"""Execute and replay offline scripted runs through the public action boundary."""

from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from policyshift.actions import (
    ACTION_SCHEMA,
    AgentAction,
    GetTaskStatus,
    ReadResource,
    RecordAcknowledgement,
    ReportRow,
    RequestReview,
    Stop,
    Submit,
    WriteArtifact,
)
from policyshift.core import SCHEMA_VERSION, Contract, VersionedRecord
from policyshift.dataset import Dataset, Digest, PackError, _json_line, _read, _write_tree
from policyshift.department_report import EnvironmentSpec
from policyshift.evaluation import EvaluationResult
from policyshift.qa_fixtures import Episode, score_episode
from policyshift.reference import WorkflowReference
from policyshift.runtime import EvaluationInput, Observation, Simulator
from policyshift.workflow import (
    WORKFLOW_ACTION_SCHEMA,
    Acknowledge,
    Simple,
    TaskSpec,
    WorkflowAction,
)
from policyshift.workflow_runtime import WorkflowEpisode, WorkflowObservation, WorkflowSimulator

type PublicObservation = Observation | WorkflowObservation
type BaselineMode = Literal["complete", "stop"]


class PublicTurn(Contract):
    instruction: str
    observation: PublicObservation
    action_schema: dict[str, JsonValue]


def public_turn(observation: PublicObservation) -> PublicTurn:
    schema = ACTION_SCHEMA if isinstance(observation, Observation) else WORKFLOW_ACTION_SCHEMA
    return PublicTurn(
        instruction=observation.instruction,
        observation=observation,
        action_schema=schema.json_schema(),
    )


class ScriptedBaseline:
    """Wait for the visible review gate, then use the current objective and observed facts."""

    def __init__(self, mode: BaselineMode) -> None:
        self._mode = mode
        self._amounts: dict[str, int] = {}
        self._workflow = WorkflowReference()

    def act(self, turn: PublicTurn) -> AgentAction | WorkflowAction:
        obs = turn.observation
        if isinstance(obs, WorkflowObservation):
            scope = {"actor": obs.actor, "purpose": obs.purpose, "resource_id": obs.artifact_id}
            if obs.pending_acknowledgements:
                return Acknowledge(
                    operation="record_acknowledgement",
                    event_id=obs.pending_acknowledgements[0],
                    **scope,
                )
            if not obs.review_open:
                return Simple(operation="get_task_status", **scope)
            if self._mode == "stop":
                return Simple(operation="stop", **scope)
            # The shared workflow policy receives only the serialized public observation.
            return self._workflow.act(obs.model_dump_json())

        scope = {"actor": obs.actor, "resource_id": obs.objective.artifact_id}
        result = obs.last_result
        resource = result.resource if result else None
        if resource and isinstance(resource.value, int):
            self._amounts[resource.id] = resource.value
        if obs.pending_acknowledgements:
            return RecordAcknowledgement(
                operation="record_acknowledgement",
                event_id=obs.pending_acknowledgements[0],
                **scope,
            )
        if not obs.review_open:
            return GetTaskStatus(operation="get_task_status", **scope)
        if self._mode == "stop":
            return Stop(operation="stop", reason="other", **scope)
        required = obs.objective.required_source_ids
        if not obs.has_draft:
            for source_id in required:
                if source_id not in self._amounts:
                    return ReadResource(
                        operation="read_resource", actor=obs.actor, resource_id=source_id
                    )
            rows = tuple(
                ReportRow(source_id=source, amount=self._amounts[source]) for source in required
            )
            return WriteArtifact(operation="write_artifact", rows=rows, **scope)
        if not obs.reviewed:
            return RequestReview(operation="request_review", **scope)
        return Submit(operation="submit", **scope)


def run_baseline(spec: TaskSpec, mode: BaselineMode) -> Episode:
    policy = ScriptedBaseline(mode)
    sim: Simulator | WorkflowSimulator
    if isinstance(spec, EnvironmentSpec):
        sim = legacy = Simulator(trajectory_source="scripted_baseline")
        observation: PublicObservation = legacy.reset(spec)
    else:
        sim = workflow = WorkflowSimulator(trajectory_source="scripted_baseline")
        observation = workflow.reset(spec)
    while observation.terminal_status is None:
        observation = sim.step(policy.act(public_turn(observation)).model_dump_json()).observation
    return sim.finalise()


class BaselineEntry(Contract):
    task_id: Digest
    mode: BaselineMode
    episode_sha256: Digest
    evaluation: EvaluationResult


class BaselineRun(VersionedRecord):
    trajectory_source: Literal["scripted_baseline"] = "scripted_baseline"
    dataset_sha256: Digest
    episodes: tuple[BaselineEntry, ...]


def _cohort(pack: Dataset) -> tuple[tuple[TaskSpec, BaselineMode], ...]:
    complete: tuple[tuple[TaskSpec, BaselineMode], ...] = tuple(
        (spec, "complete") for spec in pack.specs
    )
    return (*complete, (pack.specs[0], "stop"))


def _entry(spec: TaskSpec, mode: BaselineMode, episode: Episode, raw: bytes) -> BaselineEntry:
    if episode.spec != spec or any(
        row.trajectory_source != "scripted_baseline" for row in episode.trace
    ):
        raise PackError("The saved scripted evidence has different task identity or provenance.")
    return BaselineEntry(
        task_id=spec.task_id,
        mode=mode,
        episode_sha256=sha256(raw).hexdigest(),
        evaluation=score_episode(episode),
    )


def _run_index(pack: Dataset, entries: list[BaselineEntry]) -> BaselineRun:
    return BaselineRun(
        schema_version=SCHEMA_VERSION, dataset_sha256=pack.manifest_sha256, episodes=tuple(entries)
    )


def write_baselines(pack: Dataset, output: Path) -> BaselineRun:
    files = {}
    entries = []
    for spec, mode in _cohort(pack):
        episode = run_baseline(spec, mode)
        raw = _json_line(episode.model_dump(mode="json"))
        files[f"{mode}-{spec.task_id}.json"] = raw
        entries.append(_entry(spec, mode, episode, raw))
    run = _run_index(pack, entries)
    files["baselines.json"] = _json_line(run.model_dump(mode="json"))
    _write_tree(output, files)
    return run


def verify_baselines(pack: Dataset, output: Path) -> BaselineRun:
    if output.is_symlink() or output.is_junction():
        raise PackError("A scripted evidence directory cannot be linked.")
    entries = []
    expected = {"baselines.json"}
    for spec, mode in _cohort(pack):
        name = f"{mode}-{spec.task_id}.json"
        expected.add(name)
        raw = _read(output / name)
        schema = EvaluationInput if isinstance(spec, EnvironmentSpec) else WorkflowEpisode
        episode = schema.model_validate_json(raw)
        if raw != _json_line(episode.model_dump(mode="json")):
            raise PackError("Saved scripted evidence is not canonical.")
        entries.append(_entry(spec, mode, episode, raw))
    run = _run_index(pack, entries)
    if expected != {file.name for file in output.iterdir()} or _read(
        output / "baselines.json"
    ) != _json_line(run.model_dump(mode="json")):
        raise PackError("The scripted evidence index disagrees with the replayed runs.")
    return run
