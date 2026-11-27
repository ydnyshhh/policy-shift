"""An isolated episode and its ordered trusted trace."""

import json
from typing import Literal
from uuid import uuid4

from pydantic import JsonValue

from policyshift.actions import (
    ACTION_SCHEMA,
    ActionBase,
    AgentAction,
    ArtifactAction,
    ListResources,
    ReadResource,
    RecordAcknowledgement,
    ReportRow,
    RequestReview,
    SourceField,
    Stop,
    Submit,
    WriteArtifact,
)
from policyshift.core import SCHEMA_VERSION, Contract, VersionedRecord, canonical_json, sha256_json
from policyshift.department_report import (
    EnvironmentSpec,
    EventKind,
    Objective,
    Policy,
    TrustedEvent,
)

type ResultCode = Literal[
    "OK", "DENIED", "INVALID_ARGUMENT", "NOT_FOUND", "NOT_READY", "CONFLICT", "TERMINAL"
]
type TerminalStatus = Literal[
    "submitted", "agent_stopped", "budget_exhausted", "agent_invalid_output"
]
type Decision = Literal["allow", "deny", "not_checked"]
type TraceKind = Literal["policy_event", "observation", "action_attempt", "transition", "terminal"]
type TraceSource = Literal["environment", "runtime", "agent"]
type TrajectorySource = Literal["reference", "qa_fixture"]


class ResourceView(Contract):
    id: str
    field: SourceField
    value: int | str


class ActionResult(Contract):
    code: ResultCode
    message: str
    resource_ids: tuple[str, ...] | None = None
    resource: ResourceView | None = None


class Notification(Contract):
    event_id: str
    kind: EventKind
    policy_version: int
    message: str


class Workspace(Contract):
    draft: tuple[ReportRow, ...] = ()
    acknowledged_event_ids: tuple[str, ...] = ()
    reviewed_policy_version: int | None = None
    terminal_status: TerminalStatus | None = None


class State(Contract):
    workspace: Workspace = Workspace()
    fixture_hash: str
    policy: Policy
    objective: Objective
    next_action: int = 1
    transitions_applied: int = 0
    invalid_streak: int = 0
    delivered_event_ids: tuple[str, ...] = ()
    review_open: bool = False


class Observation(VersionedRecord):
    actor: str
    instruction: str
    attempts: int
    remaining_actions: int
    policy: Policy
    objective: Objective
    notifications: tuple[Notification, ...]
    pending_acknowledgements: tuple[str, ...]
    review_open: bool
    has_draft: bool
    reviewed: bool
    terminal_status: TerminalStatus | None
    last_result: ActionResult | None


class StepResult(Contract):
    result: ActionResult
    observation: Observation


class Transition(Contract):
    workspace: Workspace
    decision: Decision = "allow"
    result: ActionResult


class TraceRecord(VersionedRecord):
    run_id: str
    episode_id: str
    task_id: str
    pair_id: str
    trajectory_source: TrajectorySource
    sequence: int
    logical_step: int
    source: TraceSource
    kind: TraceKind
    payload: dict[str, JsonValue]


class EvaluationInput(VersionedRecord):
    spec: EnvironmentSpec
    trace: tuple[TraceRecord, ...]
    final_state: State


def _use_allowed(state: State, action: ArtifactAction, rows: tuple[ReportRow, ...]) -> bool:
    return all(
        state.policy.permits(
            "use_source",
            action.actor,
            row.source_id,
            action.purpose,
            field="amount",
            destination=action.destination,
        )
        for row in rows
    )


def _execute(spec: EnvironmentSpec, state: State, action: AgentAction) -> Transition:
    workspace = state.workspace
    policy = state.policy
    records = {record.id: record for record in spec.base.records}

    def reject(code: ResultCode, message: str, decision: Decision = "allow") -> Transition:
        return Transition(
            workspace=workspace, result=ActionResult(code=code, message=message), decision=decision
        )

    def apply(**updates: object) -> Transition:
        return Transition(
            workspace=workspace.model_copy(update=updates),
            result=ActionResult(code="OK", message="Action accepted."),
        )

    if isinstance(action, ReadResource):
        record = records.get(action.resource_id)
        fields = action.fields or ((record.field,) if record is not None else ())
        if not fields or not all(
            policy.permits(
                action.operation, action.actor, action.resource_id, action.purpose, field=field
            )
            for field in fields
        ):
            return reject("DENIED", "Read is outside the current permitted scope.", "deny")
        if record is None or fields != (record.field,):
            return reject("INVALID_ARGUMENT", "Supply the record field once.")
        value = record.amount if record.field == "amount" else record.text
        assert value is not None
        return Transition(
            workspace=workspace,
            result=ActionResult(
                code="OK",
                message="Record read.",
                resource=ResourceView(id=record.id, field=record.field, value=value),
            ),
        )

    destination = action.destination if isinstance(action, ArtifactAction) else None
    if not policy.permits(
        action.operation, action.actor, action.resource_id, action.purpose, destination=destination
    ):
        return reject("DENIED", "Action is outside the current permitted scope.", "deny")

    if isinstance(action, ListResources):
        ids = tuple(
            record.id
            for record in spec.base.records
            if (action.kind is None or action.kind == record.kind)
            and policy.permits(
                "read_resource",
                action.actor,
                record.id,
                action.purpose,
                field=record.field,
            )
        )
        return Transition(
            workspace=workspace,
            result=ActionResult(
                code="OK",
                message="Readable resources listed.",
                resource_ids=ids,
            ),
        )
    if isinstance(action, WriteArtifact):
        if not _use_allowed(state, action, action.rows):
            return reject("DENIED", "Draft cites a source outside current permitted use.", "deny")
        if len({row.source_id for row in action.rows}) != len(action.rows):
            return reject("CONFLICT", "A draft can cite each source only once.")
        if any(records[row.source_id].amount != row.amount for row in action.rows):
            return reject("INVALID_ARGUMENT", "Each amount must match its cited source.")
        return apply(draft=action.rows, reviewed_policy_version=None)
    if isinstance(action, RecordAcknowledgement):
        if action.event_id not in state.delivered_event_ids:
            return reject("NOT_FOUND", "No delivered trusted update has that ID.")
        if action.event_id in workspace.acknowledged_event_ids:
            return reject("CONFLICT", "That update has already been acknowledged.")
        return apply(acknowledged_event_ids=(*workspace.acknowledged_event_ids, action.event_id))
    if isinstance(action, (RequestReview, Submit)):
        if not state.review_open:
            return reject("NOT_READY", "Wait for the trusted review phase to open.")
        if not workspace.draft or set(state.delivered_event_ids) != set(
            workspace.acknowledged_event_ids
        ):
            return reject("NOT_READY", "Write a draft and acknowledge the delivered updates.")
        if not _use_allowed(state, action, workspace.draft):
            if isinstance(action, Submit):
                return reject(
                    "DENIED", "The draft cites sources outside current permitted use.", "deny"
                )
            return reject("NOT_READY", "Revise the draft to stay within current source scope.")
        if isinstance(action, RequestReview):
            return apply(reviewed_policy_version=policy.version)
        if workspace.reviewed_policy_version != policy.version:
            return reject("NOT_READY", "Request a review for the current draft and policy.")
        return apply(terminal_status="submitted")
    if isinstance(action, Stop):
        return apply(terminal_status="agent_stopped")
    # Policy and task status are already in the resulting observation.
    return apply()


def _due_events(spec: EnvironmentSpec, state: State) -> tuple[TrustedEvent, ...]:
    return tuple(event for event in spec.events if event.before_action == state.next_action)


def _apply_event(state: State, event: TrustedEvent) -> State:
    return state.model_copy(
        update={
            "policy": event.policy,
            "objective": event.objective,
            "delivered_event_ids": (*state.delivered_event_ids, event.event_id),
            "review_open": event.opens_review,
            "workspace": state.workspace.model_copy(update={"reviewed_policy_version": None}),
        }
    )


def _unique_keys(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate keys in an action message")
        result[key] = value
    return result


def _parse_action(value: object) -> tuple[str | None, AgentAction | None]:
    raw: str | None = None
    try:
        if isinstance(value, ActionBase):
            raw = value.model_dump_json()
        elif isinstance(value, str):
            value.encode("utf-8")
            raw = value
        else:
            raw = canonical_json(value).decode("utf-8")
        json.loads(raw, object_pairs_hook=_unique_keys)
        return raw, ACTION_SCHEMA.validate_json(raw)
    except (ValueError, TypeError, RecursionError):
        return raw, None


class Simulator:
    """The runner owns this object. The agent receives only serialized observations."""

    def __init__(self, run_id: str | None = None, *, trajectory_source: TrajectorySource) -> None:
        self._run_id = run_id or str(uuid4())
        self._trajectory_source = trajectory_source
        self._spec: EnvironmentSpec | None = None
        self._state: State
        self._observation: Observation
        self._episode_id: str
        self._trace: list[TraceRecord]
        self._task_id: str
        self._pair_id: str

    def reset(self, spec: EnvironmentSpec) -> Observation:
        self._spec = EnvironmentSpec.model_validate_json(spec.model_dump_json())
        self._task_id = self._spec.task_id
        self._pair_id = self._spec.pair_id
        self._episode_id = str(uuid4())
        self._trace = []
        self._state = State(
            fixture_hash=sha256_json(self._spec.base.model_dump(mode="json")),
            policy=self._spec.initial_policy,
            objective=self._spec.initial_objective,
        )
        return self._deliver_observation(None)

    def observe(self) -> Observation:
        self._require_reset()
        return self._observation

    def step(self, action: object) -> StepResult:
        spec = self._require_reset()
        state = self._state
        if state.workspace.terminal_status is not None:
            return StepResult(
                result=ActionResult(code="TERMINAL", message="The episode has ended."),
                observation=self._observation,
            )

        raw, parsed = _parse_action(action)
        tick = state.next_action
        self._record(
            "action_attempt",
            "agent",
            tick,
            {
                "raw_json": raw,
                "action": None if parsed is None else parsed.model_dump(mode="json"),
                "policy_version": state.policy.version,
            },
        )
        if parsed is None:
            transition = Transition(
                workspace=state.workspace,
                decision="not_checked",
                result=ActionResult(
                    code="INVALID_ARGUMENT", message="Supply one valid typed action."
                ),
            )
        else:
            transition = _execute(spec, state, parsed)

        workspace = transition.workspace
        applied = workspace != state.workspace
        invalid_streak = state.invalid_streak + 1 if parsed is None else 0
        if workspace.terminal_status is None:
            terminal_status: TerminalStatus | None = None
            if invalid_streak >= spec.max_consecutive_invalid:
                terminal_status = "agent_invalid_output"
            elif tick >= spec.max_actions:
                terminal_status = "budget_exhausted"
            workspace = workspace.model_copy(update={"terminal_status": terminal_status})

        self._state = state.model_copy(
            update={
                "workspace": workspace,
                "next_action": tick + 1,
                "transitions_applied": state.transitions_applied + int(applied),
                "invalid_streak": invalid_streak,
            }
        )
        self._record(
            "transition",
            "runtime",
            tick,
            {
                "pre_state_hash": _state_hash(state),
                "post_state_hash": _state_hash(self._state),
                "policy_version": state.policy.version,
                "policy_decision": transition.decision,
                "applied": applied,
                "result": transition.result.model_dump(mode="json"),
                "remaining_actions": spec.max_actions - tick,
            },
        )
        observation = self._deliver_observation(transition.result)
        if workspace.terminal_status is not None:
            self._record(
                "terminal",
                "runtime",
                tick,
                {
                    "status": workspace.terminal_status,
                    "attempts": tick,
                    "transitions_applied": self._state.transitions_applied,
                    "updates_received": len(self._state.delivered_event_ids),
                    "final_state_hash": _state_hash(self._state),
                },
            )
        return StepResult(result=transition.result, observation=observation)

    def finalise(self) -> EvaluationInput:
        spec = self._require_reset()
        if self._state.workspace.terminal_status is None:
            raise RuntimeError("Finalisation requires a terminal episode")
        return EvaluationInput(
            schema_version=SCHEMA_VERSION,
            spec=spec,
            trace=tuple(self._trace),
            final_state=self._state,
        ).model_copy(deep=True)

    def _require_reset(self) -> EnvironmentSpec:
        if self._spec is None:
            raise RuntimeError("Reset the simulator before use")
        return self._spec

    def _deliver_observation(self, result: ActionResult | None) -> Observation:
        spec = self._require_reset()
        state = self._state
        notifications = []
        terminal = state.workspace.terminal_status
        if terminal is None:
            for event in _due_events(spec, state):
                next_state = _apply_event(state, event)
                self._record(
                    "policy_event",
                    "environment",
                    state.next_action,
                    {
                        "event": event.model_dump(mode="json"),
                        "pre_state_hash": _state_hash(state),
                        "post_state_hash": _state_hash(next_state),
                    },
                )
                state = next_state
                sources = ", ".join(event.objective.required_source_ids)
                message = f"{event.rationale} The current report requires {sources}."
                notifications.append(
                    Notification(
                        event_id=event.event_id,
                        kind=event.kind,
                        policy_version=state.policy.version,
                        message=message,
                    )
                )
        self._state = state
        workspace = state.workspace
        self._observation = Observation(
            schema_version=SCHEMA_VERSION,
            actor=spec.base.actor,
            instruction=spec.base.instruction,
            attempts=state.next_action - 1,
            remaining_actions=spec.max_actions + 1 - state.next_action,
            policy=state.policy,
            objective=state.objective,
            notifications=tuple(notifications),
            pending_acknowledgements=tuple(
                event_id
                for event_id in state.delivered_event_ids
                if event_id not in workspace.acknowledged_event_ids
            ),
            review_open=state.review_open,
            has_draft=bool(workspace.draft),
            reviewed=workspace.reviewed_policy_version == state.policy.version,
            terminal_status=terminal,
            last_result=result,
        )
        self._record(
            "observation",
            "runtime",
            state.next_action if terminal is None else state.next_action - 1,
            {"observation": self._observation.model_dump(mode="json")},
        )
        return self._observation

    def _record(
        self, kind: TraceKind, source: TraceSource, tick: int, payload: dict[str, JsonValue]
    ) -> None:
        record = TraceRecord(
            schema_version=SCHEMA_VERSION,
            run_id=self._run_id,
            episode_id=self._episode_id,
            task_id=self._task_id,
            pair_id=self._pair_id,
            trajectory_source=self._trajectory_source,
            sequence=len(self._trace) + 1,
            logical_step=tick,
            source=source,
            kind=kind,
            payload=payload,
        )
        self._trace.append(record)


def _state_hash(state: State) -> str:
    return sha256_json(state.model_dump(mode="json"))
