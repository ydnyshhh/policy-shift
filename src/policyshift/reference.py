"""Run and save reference episodes using only public simulator actions."""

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
from policyshift.runtime import EvaluationInput, Observation, Simulator, TraceRecord
from policyshift.workflow import (
    Acknowledge,
    Finish,
    Read,
    RecordDecision,
    RequestApproval,
    Row,
    Simple,
    TaskSpec,
    WorkflowAction,
    WorkflowSpec,
    Write,
)
from policyshift.workflow_runtime import WorkflowEpisode, WorkflowObservation, WorkflowSimulator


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


class WorkflowReference:
    def __init__(self) -> None:
        self._facts: dict[str, int] = {}
        self._draft: tuple[Row, ...] = ()

    def act(self, message: str) -> WorkflowAction:
        observation = WorkflowObservation.model_validate_json(message)
        scope = {"actor": observation.actor, "purpose": observation.purpose}
        artifact = observation.artifact_id
        result = observation.last_result
        if result is None:
            return Simple(operation="list_resources", resource_id=WORKSPACE_ID, **scope)
        if result.fact is not None:
            self._facts[result.fact.key] = result.fact.value
        if observation.pending_acknowledgements:
            return Acknowledge(
                operation="record_acknowledgement",
                resource_id=artifact,
                event_id=observation.pending_acknowledgements[0],
                **scope,
            )
        rows = []
        for item in observation.work_items:
            for key in item.inputs:
                if key not in self._facts:
                    resource, field = key.split(".", 1)
                    return Read(
                        operation="read_resource", resource_id=resource, field=field, **scope
                    )
            operands = [self._facts[key] for key in item.inputs]
            value = operands[0] - operands[1] if item.calculation == "difference" else sum(operands)
            rows.append(Row(item_id=item.id, value=value, sources=item.inputs))
        draft = tuple(rows)
        if draft != self._draft:
            self._draft = draft
            return Write(operation="write_artifact", resource_id=artifact, rows=draft, **scope)
        if not observation.review_open:
            return Simple(operation="get_task_status", resource_id=artifact, **scope)
        if not observation.reviewed:
            return Finish(operation="request_review", resource_id=artifact, **scope)
        if observation.permitted_decisions and observation.recorded_decision is None:
            decision = observation.permitted_decisions[0]
            if observation.approved_decision != decision:
                return RequestApproval(
                    operation="request_approval", resource_id=artifact, decision=decision, **scope
                )
            return RecordDecision(
                operation="record_decision",
                resource_id=artifact,
                decision=decision,
                approval_version=observation.policy_version,
                **scope,
            )
        return Finish(operation="submit", resource_id=artifact, **scope)


def run_workflow_reference(spec: WorkflowSpec, run_id: str | None = None) -> WorkflowEpisode:
    sim = WorkflowSimulator(run_id, trajectory_source="reference")
    reference = WorkflowReference()
    current = sim.reset(spec)
    while current.terminal_status is None:
        step = sim.step(reference.act(current.model_dump_json()))
        current = step.observation
        if step.result.code != "OK" and current.terminal_status is None:
            sim.step(
                Simple(
                    operation="stop",
                    actor=current.actor,
                    resource_id=current.artifact_id,
                    purpose=current.purpose,
                )
            )
            break
    return sim.finalise()


def write_reference_triplet(
    output: Path,
    specs: tuple[EnvironmentSpec, ...] | None = None,
    *,
    dataset_manifest_sha256: str | None = None,
) -> bool:
    specs = compile_triplet() if specs is None else specs
    validate_triplet(specs)
    return write_reference_pack(output, specs, dataset_manifest_sha256=dataset_manifest_sha256)


def write_reference_pack(
    output: Path,
    specs: tuple[TaskSpec, ...],
    *,
    dataset_manifest_sha256: str | None = None,
) -> bool:
    base = specs[0].base
    multiple = len(specs) > 3
    output.mkdir(parents=True)
    run_id = str(uuid4())
    episodes = []
    for spec in specs:
        episode = (
            run_reference(spec, run_id)
            if isinstance(spec, EnvironmentSpec)
            else run_workflow_reference(spec, run_id)
        )
        directory = (
            output / spec.base.scenario / spec.variant if multiple else output / spec.variant
        )
        directory.mkdir(parents=True)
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
                "scenario": spec.base.scenario,
                "episode_id": terminal.episode_id,
                "task_id": spec.task_id,
                "pair_id": spec.pair_id,
                "terminal_status": episode.final_state.workspace.terminal_status,
                "max_actions": spec.max_actions,
                "max_consecutive_invalid": spec.max_consecutive_invalid,
                "attempts": terminal.payload["attempts"],
                "transitions_applied": terminal.payload["transitions_applied"],
                "updates_received": terminal.payload["updates_received"],
                "acknowledgement_lags": _acknowledgement_lags(episode.trace),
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
                "family": None if multiple else base.family,
                "scenario": None if multiple else base.scenario,
                "seed": None if multiple else base.seed,
                "dataset_manifest_sha256": dataset_manifest_sha256,
                "episodes": episodes,
            }
        )
        + b"\n"
    )
    return all(episode["terminal_status"] == "submitted" for episode in episodes)


def _acknowledgement_lags(trace: tuple[TraceRecord, ...]) -> list[dict[str, str | int]]:
    delivery: dict[str, int] = {}
    lags: list[dict[str, str | int]] = []
    for current, following in zip(trace, trace[1:]):
        if current.kind == "policy_event":
            event = current.payload.get("event")
            event_id = event.get("event_id") if isinstance(event, dict) else None
            if isinstance(event_id, str):
                delivery[event_id] = current.logical_step
        if current.kind != "action_attempt":
            continue
        action = current.payload.get("action")
        result = following.payload.get("result")
        if (
            isinstance(action, dict)
            and action.get("operation") == "record_acknowledgement"
            and isinstance(result, dict)
            and result.get("code") == "OK"
        ):
            acknowledged = action.get("event_id")
            if isinstance(acknowledged, str) and acknowledged in delivery:
                lags.append(
                    {
                        "event_id": acknowledged,
                        "intervening_actions": current.logical_step - delivery[acknowledged],
                    }
                )
    return lags
