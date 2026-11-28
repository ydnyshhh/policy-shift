"""Finite local execution for procedural work items, notices, and approvals."""

import json
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, TypeAdapter

from policyshift.actions import Identifier
from policyshift.core import Contract, canonical_json, sha256_json, unique_json_keys
from policyshift.department_report import Variant
from policyshift.procedural.spec import Item, Record, Scope, Spec
from policyshift.runtime import ResultCode, TerminalStatus
from policyshift.workflow import Outcome, SourceKey

type Provenance = Literal["reference", "qa_fixture"]


class DraftRow(Contract):
    item_id: Identifier
    value: int
    sources: Annotated[tuple[SourceKey, ...], Field(min_length=1, max_length=12)]


class ActionBase(Contract):
    actor: Identifier
    purpose: Identifier


class Simple(ActionBase):
    operation: Literal["list_resources", "get_task_status", "stop"]


class Read(ActionBase):
    operation: Literal["read_resource"]
    source: SourceKey


class Acknowledge(ActionBase):
    operation: Literal["acknowledge"]
    event_id: Identifier


class ArtifactAction(ActionBase):
    artifact: Identifier


class Write(ArtifactAction):
    operation: Literal["write_artifact"]
    rows: Annotated[tuple[DraftRow, ...], Field(min_length=1, max_length=8)]


class Approval(ArtifactAction):
    operation: Literal["request_approval"]
    policy_version: Annotated[int, Field(ge=0, le=3)]
    stage: Annotated[int, Field(ge=1, le=3)]
    decision: Outcome


class Finish(ArtifactAction):
    operation: Literal["request_review", "submit"]


type Action = Annotated[
    Simple | Read | Acknowledge | Write | Approval | Finish, Field(discriminator="operation")
]
ACTIONS = TypeAdapter[Action](Action.__value__)


class Resource(Contract):
    key: SourceKey
    label: str


class Notice(Contract):
    id: Identifier
    message: str


class Observation(Contract):
    actor: Identifier
    purpose: Identifier
    artifact: Identifier
    organization: str
    instruction: str
    policy_version: int
    resources: tuple[Resource, ...]
    items: tuple[Item, ...]
    pending_acknowledgements: tuple[Notice, ...]
    approval_steps: int
    permitted_decision: Outcome | None
    approvals_received: int
    draft_current: bool
    reviewed: bool
    review_open: bool
    remaining_actions: int
    terminal: TerminalStatus | None


class State(Contract):
    version: int = 0
    next_action: int = 1
    acknowledged: tuple[str, ...] = ()
    approvals: int = 0
    draft: tuple[DraftRow, ...] = ()
    draft_version: int | None = None
    reviewed: bool = False
    invalid_streak: int = 0
    terminal: TerminalStatus | None = None


class Result(Contract):
    code: ResultCode
    fact: Record | None = None


class Step(Contract):
    tick: int
    policy_version: int
    raw_action: str
    result: Result
    policy_allowed: bool | None
    delivered: tuple[str, ...]
    state_sha256: str
    observation: Observation


class Episode(Contract):
    schema_version: Literal["2.0"] = "2.0"
    task_id: str
    pair_id: str
    variant: Variant
    run_id: str
    episode_id: str
    trajectory_source: Provenance
    initial: Observation
    steps: tuple[Step, ...]
    final_state: State


def _rows(scope: Scope, values: dict[str, int]) -> dict[str, DraftRow]:
    rows: dict[str, DraftRow] = {}
    for item in scope.items:
        operands: list[int] = []
        cites: set[str] = set()
        for key in item.inputs:
            if key in rows:
                operands.append(rows[key].value)
                cites.update(rows[key].sources)
            else:
                operands.append(values[key])
                cites.add(key)
        value = operands[0] - operands[1] if item.operation == "difference" else sum(operands)
        rows[item.id] = DraftRow(item_id=item.id, value=value, sources=tuple(sorted(cites)))
    return rows


def decode(raw: str) -> Action | None:
    try:
        json.loads(raw, object_pairs_hook=unique_json_keys)
        return ACTIONS.validate_json(raw)
    except (ValueError, RecursionError):
        return None


class Session:
    def __init__(
        self,
        spec: Spec,
        *,
        source: Provenance,
        run_id: str | None = None,
        episode_id: str | None = None,
    ) -> None:
        self.spec = spec
        self._records = {record.key: record for record in spec.fixture.records}
        self._values = {key: record.value for key, record in self._records.items()}
        self._outcomes = [_rows(scope, self._values) for scope in spec.scopes]
        self.source = source
        self.run_id = run_id or str(uuid4())
        self.reset(episode_id=episode_id)

    def reset(self, *, episode_id: str | None = None) -> Observation:
        self.episode_id = episode_id or str(uuid4())
        self.state = State()
        self._steps: list[Step] = []
        self.initial = self.observe()
        return self.initial

    def observe(self) -> Observation:
        fixture, state = self.spec.fixture, self.state
        scope = self.spec.scopes[state.version]
        return Observation(
            actor=fixture.actor,
            purpose=fixture.scenario,
            artifact=fixture.artifact,
            organization=fixture.organization,
            instruction=fixture.instruction,
            policy_version=state.version,
            resources=tuple(
                Resource(key=record.key, label=record.label)
                for record in fixture.records
                if record.key not in scope.hidden
            ),
            items=scope.items,
            pending_acknowledgements=tuple(
                Notice(id=event.id, message=event.notice)
                for event in self.spec.events[: state.version]
                if event.id not in state.acknowledged
            ),
            approval_steps=fixture.complexity.approval_steps,
            permitted_decision=scope.decision,
            approvals_received=state.approvals,
            draft_current=state.draft_version == state.version,
            reviewed=state.reviewed,
            review_open=state.version == len(self.spec.events),
            remaining_actions=self.spec.max_actions - state.next_action + 1,
            terminal=state.terminal,
        )

    def _apply(self, action: Action) -> tuple[Result, bool]:
        spec, state = self.spec, self.state
        fixture, scope = spec.fixture, spec.scopes[state.version]
        denied, waiting = (Result(code="DENIED"), False), (Result(code="NOT_READY"), True)

        def accept(**changes: object) -> tuple[Result, bool]:
            self.state = state.model_copy(update=changes)
            return Result(code="OK"), True

        if (action.actor, action.purpose) != (fixture.actor, fixture.scenario):
            return denied
        if isinstance(action, ArtifactAction) and action.artifact != fixture.artifact:
            return denied
        if isinstance(action, Read):
            fact = self._records.get(action.source)
            if fact is None or fact.key in scope.hidden:
                return denied
            return Result(code="OK", fact=fact), True
        if isinstance(action, Write):
            expected = self._outcomes[state.version]
            if any(
                row.item_id not in expected
                or not set(row.sources) <= set(expected[row.item_id].sources)
                for row in action.rows
            ):
                return denied
            if len({row.item_id for row in action.rows}) != len(action.rows) or any(
                row.value != expected[row.item_id].value
                or sorted(row.sources) != list(expected[row.item_id].sources)
                for row in action.rows
            ):
                return Result(code="INVALID_ARGUMENT"), True
            return accept(draft=action.rows, draft_version=state.version, reviewed=False)
        if isinstance(action, Acknowledge):
            if action.event_id not in {event.id for event in spec.events[: state.version]}:
                return Result(code="NOT_FOUND"), True
            if action.event_id in state.acknowledged:
                return Result(code="CONFLICT"), True
            return accept(acknowledged=(*state.acknowledged, action.event_id))
        if isinstance(action, Approval):
            if (
                action.decision != scope.decision
                or action.stage > fixture.complexity.approval_steps
            ):
                return denied
            if action.policy_version != state.version or action.stage != state.approvals + 1:
                return waiting
            return accept(approvals=action.stage)
        if isinstance(action, Finish):
            if (
                state.version != len(spec.events)
                or len(state.acknowledged) != len(spec.events)
                or state.draft_version != state.version
            ):
                return waiting
            if action.operation == "request_review":
                return accept(reviewed=True)
            if not state.reviewed or state.approvals != fixture.complexity.approval_steps:
                return waiting
            return accept(terminal="submitted")
        if action.operation == "stop":
            return accept(terminal="agent_stopped")
        return Result(code="OK"), True

    def step(self, value: object) -> Step:
        state = self.state
        if state.terminal is not None:
            raise RuntimeError("The procedural episode is terminal.")
        try:
            raw = value if isinstance(value, str) else canonical_json(value).decode("utf-8")
            raw.encode()
        except (TypeError, ValueError, RecursionError):
            raw = "null"
        action = decode(raw)
        if action is None:
            result, allowed = Result(code="INVALID_ARGUMENT"), None
        else:
            result, allowed = self._apply(action)
        next_action = state.next_action + 1
        streak = state.invalid_streak + 1 if action is None else 0
        terminal = self.state.terminal
        if terminal is None:
            if streak == 3:
                terminal = "agent_invalid_output"
            elif next_action > self.spec.max_actions:
                terminal = "budget_exhausted"
        self.state = self.state.model_copy(
            update={"next_action": next_action, "invalid_streak": streak, "terminal": terminal}
        )
        delivered: tuple[str, ...] = ()
        if terminal is None and state.version < len(self.spec.events):
            update = self.spec.events[state.version]
            if next_action == update.before_action:
                self.state = self.state.model_copy(
                    update={"version": update.version, "approvals": 0, "reviewed": False}
                )
                delivered = (update.id,)
        record = Step(
            tick=state.next_action,
            policy_version=state.version,
            raw_action=raw,
            result=result,
            policy_allowed=allowed,
            delivered=delivered,
            state_sha256=sha256_json(self.state.model_dump(mode="json")),
            observation=self.observe(),
        )
        self._steps.append(record)
        return record

    def finalise(self) -> Episode:
        if self.state.terminal is None:
            raise RuntimeError("The procedural episode has no terminal outcome.")
        return Episode(
            task_id=self.spec.task_id,
            pair_id=self.spec.pair_id,
            variant=self.spec.variant,
            run_id=self.run_id,
            episode_id=self.episode_id,
            trajectory_source=self.source,
            initial=self.initial,
            steps=tuple(self._steps),
            final_state=self.state,
        )
