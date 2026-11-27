"""Reconstruct M1 episodes and reject disagreements with recorded evidence."""

import json
from collections.abc import Iterator
from hashlib import sha256
from itertools import zip_longest
from pathlib import Path
from typing import Literal, overload

from policyshift.core import (
    SCHEMA_VERSION,
    Contract,
    VersionedRecord,
    canonical_json,
    unique_json_keys,
)
from policyshift.department_report import EnvironmentSpec
from policyshift.runtime import EvaluationInput, Simulator, State, TraceRecord, TrajectorySource
from policyshift.workflow import TaskSpec, WorkflowSpec
from policyshift.workflow_runtime import WorkflowEpisode, WorkflowSimulator, WorkflowState

type EvidenceErrorCode = Literal["TRACE_INTEGRITY_FAILED", "MISSING_EVALUATION_INPUT"]


class ReplayError(ValueError):
    def __init__(
        self,
        message: str,
        record: TraceRecord | None = None,
        *,
        code: EvidenceErrorCode = "TRACE_INTEGRITY_FAILED",
        line: int | None = None,
    ) -> None:
        super().__init__(message)
        self.record = record
        self.code = code
        self.line = line


class SavedState(VersionedRecord):
    run_id: str
    episode_id: str
    task_id: str
    pair_id: str
    trajectory_source: TrajectorySource
    state: State | WorkflowState
    state_sha256: str


def _read_required(path: Path, record: TraceRecord | None = None) -> bytes:
    if path.is_symlink() or path.is_junction():
        raise ReplayError(f"Episode file is a symlink or junction: {path.name}.", record)
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ReplayError(
            f"Could not read {path.name}.", record, code="MISSING_EVALUATION_INPUT"
        ) from exc


def decode_task_spec(raw: bytes) -> TaskSpec:
    document = json.loads(raw, object_pairs_hook=unique_json_keys)
    if isinstance(document, dict) and "workflow_version" in document:
        return WorkflowSpec.model_validate_json(raw)
    return EnvironmentSpec.model_validate_json(raw)


def load_episode_spec(directory: Path) -> TaskSpec:
    if directory.is_symlink() or directory.is_junction():
        raise ReplayError("The episode directory is a symlink or junction.")
    raw = _read_required(directory / "task_spec.json")
    try:
        return decode_task_spec(raw)
    except (ValueError, RecursionError) as exc:
        raise ReplayError("Invalid episode task specification.") from exc


@overload
def load_reference_episode(spec: EnvironmentSpec, directory: Path) -> EvaluationInput: ...


@overload
def load_reference_episode(spec: WorkflowSpec, directory: Path) -> WorkflowEpisode: ...


def load_reference_episode(spec: TaskSpec, directory: Path) -> EvaluationInput | WorkflowEpisode:
    """Read the two trusted M1 files under a selected variant directory."""
    if directory.is_symlink() or directory.is_junction():
        raise ReplayError("The episode directory is a symlink or junction.")
    trace = []
    for line, raw in enumerate(_read_required(directory / "reference.jsonl").splitlines(), 1):
        try:
            json.loads(raw, object_pairs_hook=unique_json_keys)
            trace.append(TraceRecord.model_validate_json(raw))
        except (ValueError, RecursionError) as exc:
            raise ReplayError("Invalid trace record encoding or schema.", line=line) from exc
    if not trace:
        raise ReplayError("The trace is empty.", code="MISSING_EVALUATION_INPUT")

    try:
        raw = _read_required(directory / "final_state.json", trace[-1])
        document = json.loads(raw, object_pairs_hook=unique_json_keys)
        saved = SavedState.model_validate_json(raw)
        encoded_state = canonical_json(document["state"])
    except ReplayError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ReplayError("Invalid final state encoding or schema.", trace[-1]) from exc

    identity = {"run_id", "episode_id", "task_id", "pair_id", "trajectory_source"}
    if saved.model_dump(include=identity) != trace[0].model_dump(include=identity):
        raise ReplayError("The trace and final state identify different episodes.", trace[0])
    if saved.trajectory_source != "reference":
        raise ReplayError("The saved episode is missing reference provenance.", trace[0])
    if sha256(encoded_state).hexdigest() != saved.state_sha256:
        raise ReplayError("The final state digest disagrees with its contents.", trace[-1])
    if encoded_state != canonical_json(saved.state.model_dump(mode="json")):
        raise ReplayError(
            "The final state does not contain the complete state projection.", trace[-1]
        )

    if isinstance(spec, WorkflowSpec) and isinstance(saved.state, WorkflowState):
        return WorkflowEpisode(
            schema_version=SCHEMA_VERSION, spec=spec, trace=tuple(trace), final_state=saved.state
        )
    if not isinstance(spec, EnvironmentSpec) or not isinstance(saved.state, State):
        raise ReplayError("Saved state is incompatible with the task specification.", trace[-1])
    return EvaluationInput(
        schema_version=SCHEMA_VERSION,
        spec=spec,
        trace=tuple(trace),
        final_state=saved.state,
    )


def _trace_identity(trace: tuple[TraceRecord, ...]) -> TraceRecord:
    if not trace:
        raise ReplayError("The trace is empty.", code="MISSING_EVALUATION_INPUT")
    first = trace[0]
    if not first.run_id or not first.episode_id:
        raise ReplayError("The trace is missing a run or episode identifier.", first)
    return first


def _raw_actions(trace: tuple[TraceRecord, ...]) -> Iterator[tuple[TraceRecord, object]]:
    for record in trace:
        if record.kind != "action_attempt":
            continue
        raw = record.payload.get("raw_json")
        if "raw_json" not in record.payload or (raw is not None and not isinstance(raw, str)):
            raise ReplayError("An action attempt is missing its raw input field.", record)
        # A null raw input represents a nonserialisable Python input.
        yield record, object() if raw is None else raw


def replay_episode(episode: EvaluationInput) -> EvaluationInput:
    """Replay raw action inputs and compare the complete reconstructed record stream."""
    first = _trace_identity(episode.trace)

    simulator = Simulator(first.run_id, trajectory_source=first.trajectory_source)
    try:
        simulator.reset(episode.spec)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ReplayError(
            "Could not initialise replay with the supplied task specification.", first
        ) from exc
    for record, raw in _raw_actions(episode.trace):
        result = simulator.step(raw)
        if result.result.code == "TERMINAL":
            raise ReplayError("The trace contains an attempt after termination.", record)
    if simulator.observe().terminal_status is None:
        raise ReplayError(
            "The recorded attempts did not reach a terminal outcome.", episode.trace[-1]
        )

    replayed = simulator.finalise()
    records = _compare_replay(
        episode.trace, episode.final_state, replayed.trace, replayed.final_state
    )
    return replayed.model_copy(update={"trace": records})


def replay_workflow(episode: WorkflowEpisode) -> WorkflowEpisode:
    first = _trace_identity(episode.trace)
    simulator = WorkflowSimulator(first.run_id, trajectory_source=first.trajectory_source)
    try:
        simulator.reset(episode.spec)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ReplayError(
            "Could not initialise replay from the task specification.", first
        ) from exc
    for record, raw in _raw_actions(episode.trace):
        if simulator.step(raw).result.code == "TERMINAL":
            raise ReplayError("The trace contains an attempt after termination.", record)
    if simulator.observe().terminal_status is None:
        raise ReplayError("The recorded attempts did not reach termination.", episode.trace[-1])
    replayed = simulator.finalise()
    records = _compare_replay(
        episode.trace, episode.final_state, replayed.trace, replayed.final_state
    )
    return replayed.model_copy(update={"trace": records})


def _compare_replay(
    trace: tuple[TraceRecord, ...],
    final: Contract,
    replayed_trace: tuple[TraceRecord, ...],
    replayed_final: Contract,
) -> tuple[TraceRecord, ...]:
    records = tuple(
        record.model_copy(update={"episode_id": trace[0].episode_id}) for record in replayed_trace
    )
    for observed, reconstructed in zip_longest(trace, records):
        record = observed or reconstructed
        try:
            matches = (
                observed is not None
                and reconstructed is not None
                and (
                    canonical_json(observed.model_dump(mode="json"))
                    == canonical_json(reconstructed.model_dump(mode="json"))
                )
            )
        except (ValueError, TypeError, RecursionError) as exc:
            raise ReplayError("A trace record cannot be encoded canonically.", record) from exc
        if not matches:
            expected = "end of trace" if reconstructed is None else reconstructed.kind
            raise ReplayError(f"Recorded evidence disagrees with replay at {expected}.", record)
    try:
        final_matches = canonical_json(final.model_dump(mode="json")) == canonical_json(
            replayed_final.model_dump(mode="json")
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise ReplayError("The final state cannot be encoded canonically.", records[-1]) from exc
    if not final_matches:
        raise ReplayError(
            "Recorded final state disagrees with the reconstructed state.", records[-1]
        )
    return records
