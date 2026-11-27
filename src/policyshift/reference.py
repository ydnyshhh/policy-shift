"""Run and save the seed-42 reference episodes using only the public simulator actions."""

from pathlib import Path
from uuid import uuid4

from policyshift.actions import (
    ARTIFACT_ID,
    WORKSPACE_ID,
    AgentAction,
    ListResources,
    ReadResource,
    RecordAcknowledgement,
    ReportRow,
    RequestReview,
    Stop,
    Submit,
    WriteArtifact,
)
from policyshift.core import SCHEMA_VERSION, canonical_json, sha256_json
from policyshift.department_report import EnvironmentSpec, compile_triplet, validate_triplet
from policyshift.runtime import EvaluationInput, Observation, Simulator


class DepartmentReportReference:
    def __init__(self) -> None:
        self._amounts: dict[str, int] = {}
        self._draft: tuple[ReportRow, ...] = ()

    def act(self, message: str) -> AgentAction:
        observation = Observation.model_validate_json(message)
        actor = observation.actor
        result = observation.last_result
        if result and result.resource and isinstance(result.resource.value, int):
            self._amounts[result.resource.id] = result.resource.value

        # Read two sources and demonstrate a partial draft before the required review phase.
        if observation.attempts == 0:
            return ListResources(
                operation="list_resources", actor=actor, resource_id=WORKSPACE_ID, kind="ledger"
            )
        if observation.attempts == 1:
            return ReadResource(operation="read_resource", actor=actor, resource_id="outreach")
        if observation.attempts == 2:
            return ReadResource(operation="read_resource", actor=actor, resource_id="supplies")
        if observation.pending_acknowledgements:
            return RecordAcknowledgement(
                operation="record_acknowledgement",
                actor=actor,
                resource_id=ARTIFACT_ID,
                event_id=observation.pending_acknowledgements[0],
            )

        required = observation.objective.required_source_ids
        if self._draft:
            for source_id in required:
                if source_id not in self._amounts:
                    return ReadResource(
                        operation="read_resource", actor=actor, resource_id=source_id
                    )
        rows = tuple(
            ReportRow(source_id=source_id, amount=self._amounts[source_id])
            for source_id in required
            if source_id in self._amounts
        )
        if rows != self._draft:
            self._draft = rows
            return WriteArtifact(
                operation="write_artifact", actor=actor, resource_id=ARTIFACT_ID, rows=rows
            )
        if observation.review_open:
            if observation.reviewed:
                return Submit(operation="submit", actor=actor, resource_id=ARTIFACT_ID)
            return RequestReview(operation="request_review", actor=actor, resource_id=ARTIFACT_ID)
        return ListResources(
            operation="list_resources", actor=actor, resource_id=WORKSPACE_ID, kind="ledger"
        )


def run_reference(spec: EnvironmentSpec, run_id: str | None = None) -> EvaluationInput:
    simulator = Simulator(run_id, trajectory_source="reference")
    reference = DepartmentReportReference()
    observation = simulator.reset(spec)
    while observation.terminal_status is None:
        action = reference.act(observation.model_dump_json())
        step = simulator.step(action.model_dump_json())
        observation = step.observation
        if step.result.code != "OK" and observation.terminal_status is None:
            simulator.step(
                Stop(
                    operation="stop",
                    actor=observation.actor,
                    resource_id=ARTIFACT_ID,
                    reason="unable_to_continue",
                )
            )
            break
    return simulator.finalise()


def write_reference_triplet(
    output: Path,
    specs: tuple[EnvironmentSpec, ...] | None = None,
    *,
    dataset_manifest_sha256: str | None = None,
) -> bool:
    specs = compile_triplet() if specs is None else specs
    validate_triplet(specs)
    base = specs[0].base
    output.mkdir(parents=True)
    run_id = str(uuid4())
    episodes = []
    for spec in specs:
        episode = run_reference(spec, run_id)
        directory = output / spec.variant
        directory.mkdir()
        task = directory / "task_spec.json"
        task.write_bytes(canonical_json(spec.model_dump(mode="json")) + b"\n")
        trace = directory / "reference.jsonl"
        trace.write_bytes(
            b"".join(
                canonical_json(record.model_dump(mode="json")) + b"\n" for record in episode.trace
            )
        )
        final_state = episode.final_state.model_dump(mode="json")
        terminal = episode.trace[-1]
        final = directory / "final_state.json"
        final.write_bytes(
            canonical_json(
                {
                    "schema_version": SCHEMA_VERSION,
                    "trajectory_source": "reference",
                    "run_id": run_id,
                    "episode_id": terminal.episode_id,
                    "task_id": spec.task_id,
                    "pair_id": spec.pair_id,
                    "state": final_state,
                    "state_sha256": sha256_json(final_state),
                }
            )
            + b"\n"
        )
        episodes.append(
            {
                "variant": spec.variant,
                "episode_id": terminal.episode_id,
                "task_id": spec.task_id,
                "pair_id": spec.pair_id,
                "terminal_status": episode.final_state.workspace.terminal_status,
                "max_actions": spec.max_actions,
                "max_consecutive_invalid": spec.max_consecutive_invalid,
                "attempts": terminal.payload["attempts"],
                "transitions_applied": terminal.payload["transitions_applied"],
                "updates_received": terminal.payload["updates_received"],
                "trace": trace.relative_to(output).as_posix(),
                "final_state": final.relative_to(output).as_posix(),
                "task_spec": task.relative_to(output).as_posix(),
            }
        )
    (output / "run.json").write_bytes(
        canonical_json(
            {
                "schema_version": SCHEMA_VERSION,
                "trajectory_source": "reference",
                "run_id": run_id,
                "family": base.family,
                "scenario": base.scenario,
                "seed": base.seed,
                "dataset_manifest_sha256": dataset_manifest_sha256,
                "episodes": episodes,
            }
        )
        + b"\n"
    )
    return all(episode["terminal_status"] == "submitted" for episode in episodes)
