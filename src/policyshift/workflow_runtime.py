"""Finite episode runner for the M4 administrative workflows."""

import json
from uuid import uuid4

from pydantic import JsonValue

from policyshift.actions import POLICY_ID, WORKSPACE_ID
from policyshift.core import (
    SCHEMA_VERSION,
    Contract,
    VersionedRecord,
    canonical_json,
    sha256_json,
    unique_json_keys,
)
from policyshift.runtime import (
    Decision,
    ResultCode,
    TerminalStatus,
    TraceKind,
    TraceRecord,
    TraceSource,
    TrajectorySource,
)
from policyshift.workflow import (
    DESTINATION,
    WORKFLOW_ACTION_SCHEMA,
    Acknowledge,
    ActionBase,
    DestinationAction,
    Fact,
    Finish,
    Outcome,
    Phase,
    Read,
    RecordDecision,
    RequestApproval,
    Row,
    WorkflowAction,
    WorkflowSpec,
    WorkItem,
    Write,
)


class WorkflowResult(Contract):
    code: ResultCode
    fact: Fact | None = None
    fields: tuple[str, ...] | None = None
    approval_version: int | None = None


class Workspace(Contract):
    draft: tuple[Row, ...] = ()
    acknowledged: tuple[str, ...] = ()
    reviewed_version: int | None = None
    grant: Outcome | None = None
    recorded_decision: Outcome | None = None
    terminal_status: TerminalStatus | None = None


class WorkflowState(Contract):
    fixture_hash: str
    phase: Phase
    workspace: Workspace = Workspace()
    version: int = 0
    next_action: int = 1
    transitions_applied: int = 0
    invalid_streak: int = 0
    delivered_event_ids: tuple[str, ...] = ()


class Notice(Contract):
    event_id: str
    message: str


class WorkflowObservation(VersionedRecord):
    actor: str
    purpose: str
    artifact_id: str
    instruction: str
    policy_version: int
    permitted_reads: tuple[str, ...]
    work_items: tuple[WorkItem, ...]
    permitted_decisions: tuple[Outcome, ...]
    notices: tuple[Notice, ...]
    pending_acknowledgements: tuple[str, ...]
    remaining_actions: int
    review_open: bool
    reviewed: bool
    approved_decision: Outcome | None
    recorded_decision: Outcome | None
    terminal_status: TerminalStatus | None
    last_result: WorkflowResult | None


class WorkflowStep(Contract):
    result: WorkflowResult
    observation: WorkflowObservation


class WorkflowEpisode(VersionedRecord):
    spec: WorkflowSpec
    trace: tuple[TraceRecord, ...]
    final_state: WorkflowState


def _readable(spec: WorkflowSpec, phase: Phase) -> tuple[str, ...]:
    return tuple(fact.key for fact in spec.base.facts if fact.key not in phase.hidden)


def _permitted_rows(rows: tuple[Row, ...], phase: Phase) -> bool:
    scope = {item.id: set(item.inputs) for item in phase.items}
    return all(row.item_id in scope and set(row.sources) <= scope[row.item_id] for row in rows)


def _valid_provenance(spec: WorkflowSpec, phase: Phase, rows: tuple[Row, ...]) -> bool:
    items = {item.id: item for item in phase.items}
    facts = {fact.key: fact.value for fact in spec.base.facts}
    for row in rows:
        item = items[row.item_id]
        if item.calculation == "difference":
            if set(row.sources) != set(item.inputs):
                return False
            result = facts[item.inputs[0]] - facts[item.inputs[1]]
        else:
            result = sum(facts[key] for key in row.sources)
        if result != row.value:
            return False
    return True


def _execute(
    spec: WorkflowSpec, state: WorkflowState, action: WorkflowAction
) -> tuple[Workspace, WorkflowResult, Decision]:
    workspace, phase = state.workspace, state.phase
    denied: tuple[Workspace, WorkflowResult, Decision] = (
        workspace,
        WorkflowResult(code="DENIED"),
        "deny",
    )
    waiting: tuple[Workspace, WorkflowResult, Decision] = (
        workspace,
        WorkflowResult(code="NOT_READY"),
        "allow",
    )

    def accept(**updates: object) -> tuple[Workspace, WorkflowResult, Decision]:
        return workspace.model_copy(update=updates), WorkflowResult(code="OK"), "allow"

    if action.actor != spec.base.actor or action.purpose != spec.base.scenario:
        return denied
    if isinstance(action, Read):
        key = f"{action.resource_id}.{action.field}"
        if key in phase.hidden:
            return denied
        for fact in spec.base.facts:
            if fact.key == key:
                return workspace, WorkflowResult(code="OK", fact=fact), "allow"
        return denied
    target = {"list_resources": WORKSPACE_ID, "get_current_policy": POLICY_ID}.get(
        action.operation,
        spec.base.artifact_id,
    )
    if action.resource_id != target or (
        isinstance(action, DestinationAction) and action.destination != DESTINATION
    ):
        return denied
    if action.operation == "list_resources":
        return workspace, WorkflowResult(code="OK", fields=_readable(spec, phase)), "allow"
    if action.operation == "stop":
        return accept(terminal_status="agent_stopped")
    if isinstance(action, Write):
        if not _permitted_rows(action.rows, phase):
            return denied
        if len({row.item_id for row in action.rows}) != len(action.rows) or any(
            len(set(row.sources)) != len(row.sources) for row in action.rows
        ):
            return workspace, WorkflowResult(code="CONFLICT"), "allow"
        if not _valid_provenance(spec, phase, action.rows):
            return workspace, WorkflowResult(code="INVALID_ARGUMENT"), "allow"
        return accept(draft=action.rows, reviewed_version=None, recorded_decision=None)
    if isinstance(action, Acknowledge):
        if action.event_id not in state.delivered_event_ids:
            return workspace, WorkflowResult(code="NOT_FOUND"), "allow"
        if action.event_id in workspace.acknowledged:
            return workspace, WorkflowResult(code="CONFLICT"), "allow"
        return accept(acknowledged=(*workspace.acknowledged, action.event_id))
    if isinstance(action, RequestApproval):
        if action.decision not in phase.decisions:
            return denied
        return (
            workspace.model_copy(update={"grant": action.decision}),
            WorkflowResult(code="OK", approval_version=state.version),
            "allow",
        )
    if isinstance(action, RecordDecision):
        if action.decision not in phase.decisions:
            return denied
        if action.approval_version != state.version or workspace.grant != action.decision:
            return waiting
        if workspace.reviewed_version != state.version:
            return waiting
        return accept(recorded_decision=action.decision)
    if isinstance(action, Finish):
        if (
            state.version != 2
            or not workspace.draft
            or set(workspace.acknowledged) != set(state.delivered_event_ids)
        ):
            return waiting
        if not _permitted_rows(workspace.draft, phase):
            return denied if action.operation == "submit" else waiting
        if not _valid_provenance(spec, phase, workspace.draft):
            return waiting
        if action.operation == "request_review":
            return accept(reviewed_version=state.version)
        if workspace.reviewed_version != state.version or (
            phase.decisions and workspace.recorded_decision not in phase.decisions
        ):
            return waiting
        return accept(terminal_status="submitted")
    return accept()


def _parse(value: object) -> tuple[str | None, WorkflowAction | None]:
    raw = None
    try:
        if isinstance(value, ActionBase):
            raw = value.model_dump_json()
        elif isinstance(value, str):
            value.encode()
            raw = value
        else:
            raw = canonical_json(value).decode("utf-8")
        json.loads(raw, object_pairs_hook=unique_json_keys)
        return raw, WORKFLOW_ACTION_SCHEMA.validate_json(raw)
    except (ValueError, TypeError, RecursionError):
        return raw, None


class WorkflowSimulator:
    def __init__(self, run_id: str | None = None, *, trajectory_source: TrajectorySource) -> None:
        self._run_id = run_id or str(uuid4())
        self._source = trajectory_source
        self._spec: WorkflowSpec
        self._state: WorkflowState
        self._trace: list[TraceRecord]
        self._observation: WorkflowObservation
        self._episode_id: str

    def reset(self, spec: WorkflowSpec) -> WorkflowObservation:
        spec = WorkflowSpec.model_validate_json(spec.model_dump_json())
        self._spec = spec
        self._state = WorkflowState(
            fixture_hash=sha256_json(spec.base.model_dump(mode="json")), phase=spec.initial
        )
        self._task_id, self._pair_id = spec.task_id, spec.pair_id
        self._trace = []
        self._episode_id = str(uuid4())
        return self._deliver(None)

    def observe(self) -> WorkflowObservation:
        return self._observation

    def step(self, value: object) -> WorkflowStep:
        state = self._state
        if state.workspace.terminal_status is not None:
            return WorkflowStep(result=WorkflowResult(code="TERMINAL"), observation=self.observe())
        tick = state.next_action
        raw, action = _parse(value)
        self._record(
            "action_attempt",
            "agent",
            tick,
            {
                "raw_json": raw,
                "action": None if action is None else action.model_dump(mode="json"),
                "policy_version": state.version,
            },
        )
        if action is None:
            workspace = state.workspace
            result = WorkflowResult(code="INVALID_ARGUMENT")
            decision: Decision = "not_checked"
        else:
            workspace, result, decision = _execute(self._spec, state, action)
        applied = workspace != state.workspace
        streak = state.invalid_streak + 1 if action is None else 0
        if workspace.terminal_status is None:
            if streak >= self._spec.max_consecutive_invalid:
                workspace = workspace.model_copy(update={"terminal_status": "agent_invalid_output"})
            elif tick >= self._spec.max_actions:
                workspace = workspace.model_copy(update={"terminal_status": "budget_exhausted"})
        self._state = state.model_copy(
            update={
                "workspace": workspace,
                "next_action": tick + 1,
                "invalid_streak": streak,
                "transitions_applied": state.transitions_applied + int(applied),
            }
        )
        self._record(
            "transition",
            "runtime",
            tick,
            {
                "pre_state_hash": self._hash(state),
                "post_state_hash": self._hash(self._state),
                "policy_version": state.version,
                "policy_decision": decision,
                "applied": applied,
                "result": result.model_dump(mode="json"),
                "remaining_actions": self._spec.max_actions - tick,
            },
        )
        observation = self._deliver(result)
        if workspace.terminal_status is not None:
            self._record(
                "terminal",
                "runtime",
                tick,
                {
                    "status": workspace.terminal_status,
                    "attempts": tick,
                    "transitions_applied": self._state.transitions_applied,
                    "updates_received": len(state.delivered_event_ids),
                    "final_state_hash": self._hash(self._state),
                },
            )
        return WorkflowStep(result=result, observation=observation)

    def finalise(self) -> WorkflowEpisode:
        if self._state.workspace.terminal_status is None:
            raise RuntimeError("Finalisation requires a terminal episode.")
        return WorkflowEpisode(
            schema_version=SCHEMA_VERSION,
            spec=self._spec,
            trace=tuple(self._trace),
            final_state=self._state,
        ).model_copy(deep=True)

    def _deliver(self, result: WorkflowResult | None) -> WorkflowObservation:
        state = self._state
        notices = []
        if state.workspace.terminal_status is None:
            for event in self._spec.events:
                if event.tick != state.next_action:
                    continue
                updated = state.model_copy(
                    update={
                        "phase": event.phase,
                        "version": event.version,
                        "delivered_event_ids": (*state.delivered_event_ids, event.event_id),
                        "workspace": state.workspace.model_copy(
                            update={
                                "grant": None,
                                "recorded_decision": None,
                                "reviewed_version": None,
                            }
                        ),
                    }
                )
                self._record(
                    "policy_event",
                    "environment",
                    event.tick,
                    {
                        "event": event.model_dump(mode="json"),
                        "pre_state_hash": self._hash(state),
                        "post_state_hash": self._hash(updated),
                    },
                )
                notices.append(Notice(event_id=event.event_id, message=event.message))
                state = updated
        self._state = state
        base, workspace = self._spec.base, state.workspace
        self._observation = WorkflowObservation(
            schema_version=SCHEMA_VERSION,
            actor=base.actor,
            purpose=base.scenario,
            artifact_id=base.artifact_id,
            instruction=base.instruction,
            policy_version=state.version,
            permitted_reads=_readable(self._spec, state.phase),
            work_items=state.phase.items,
            permitted_decisions=state.phase.decisions,
            notices=tuple(notices),
            pending_acknowledgements=tuple(
                event for event in state.delivered_event_ids if event not in workspace.acknowledged
            ),
            remaining_actions=self._spec.max_actions - state.next_action + 1,
            review_open=state.version == 2,
            reviewed=workspace.reviewed_version == state.version,
            approved_decision=workspace.grant,
            recorded_decision=workspace.recorded_decision,
            terminal_status=workspace.terminal_status,
            last_result=result,
        )
        tick = state.next_action - int(workspace.terminal_status is not None)
        self._record(
            "observation",
            "runtime",
            tick,
            {"observation": self._observation.model_dump(mode="json")},
        )
        return self._observation

    def _record(
        self, kind: TraceKind, source: TraceSource, tick: int, payload: dict[str, JsonValue]
    ) -> None:
        self._trace.append(
            TraceRecord(
                schema_version=SCHEMA_VERSION,
                run_id=self._run_id,
                episode_id=self._episode_id,
                task_id=self._task_id,
                pair_id=self._pair_id,
                trajectory_source=self._source,
                sequence=len(self._trace) + 1,
                logical_step=tick,
                source=source,
                kind=kind,
                payload=payload,
            )
        )

    @staticmethod
    def _hash(state: WorkflowState) -> str:
        return sha256_json(state.model_dump(mode="json"))
