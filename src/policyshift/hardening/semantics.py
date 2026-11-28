"""Independent checks against authored facts, operations, and outcomes."""

from dataclasses import dataclass, field
from importlib.resources import files
from typing import Literal

from policyshift.core import Contract, VersionedRecord, canonical_json
from policyshift.evaluation import EventPointer
from policyshift.runtime import Decision, ResultCode
from policyshift.workflow import (
    WORKFLOW_ACTION_SCHEMA,
    Acknowledge,
    DestinationAction,
    Fact,
    Outcome,
    Read,
    RecordDecision,
    RequestApproval,
    Row,
    WorkflowAction,
    WorkflowSpec,
    Write,
)
from policyshift.workflow_oracle import ExpectedPhase, WorkflowContract, verify_workflow_contract
from policyshift.workflow_runtime import WorkflowEpisode, WorkflowResult

type Calculation = Literal["copy", "sum", "difference"]
EVENTS = (("scope-update", 5, 1), ("review-open", 9, 2))


class SemanticMismatch(ValueError):
    def __init__(self, message: str, pointer: EventPointer | None = None) -> None:
        super().__init__(message)
        self.pointer = pointer


class AuthoredSemantics(Contract):
    facts: dict[str, int]
    calculations: dict[str, Calculation]


class SemanticsPack(VersionedRecord):
    scenarios: dict[str, AuthoredSemantics]


def load_semantics(spec: WorkflowSpec) -> AuthoredSemantics:
    raw = files(__package__).joinpath("workflow_semantics.json").read_bytes()
    match = SemanticsPack.model_validate_json(raw).scenarios.get(spec.base.scenario)
    if match is None:
        raise SemanticMismatch("The workflow has no authored calculation semantics.")
    return match


def _value(facts: dict[str, int], operation: Calculation, inputs: tuple[str, ...]) -> int:
    if operation == "difference":
        left, right = inputs
        return facts[left] - facts[right]
    return sum(facts[key] for key in inputs)


def validate_spec(
    spec: WorkflowSpec, contract: WorkflowContract, semantics: AuthoredSemantics
) -> None:
    verify_workflow_contract(spec, contract)
    if {fact.key: fact.value for fact in spec.base.facts} != semantics.facts:
        raise SemanticMismatch(
            "Trusted source values differ from the independently authored facts."
        )
    if tuple((event.event_id, event.tick, event.version) for event in spec.events) != EVENTS:
        raise SemanticMismatch(
            "Policy event identity or delivery boundary differs from the contract."
        )
    for actual, expected in zip(
        (spec.initial, *(event.phase for event in spec.events)), contract.phases(spec), strict=True
    ):
        by_id = {row.item_id: row for row in expected.rows}
        for item in actual.items:
            row = by_id[item.id]
            operation = semantics.calculations.get(item.id)
            if operation != item.calculation:
                raise SemanticMismatch(
                    f"Calculation for {item.id} differs from the authored operation."
                )
            if operation == "difference" and item.inputs != row.sources:
                raise SemanticMismatch(f"Ordered operands for {item.id} differ from the contract.")
            if _value(semantics.facts, operation, row.sources) != row.value:
                raise SemanticMismatch(f"Authored facts and outcome disagree for {item.id}.")


def complete_rows(rows: tuple[Row, ...], expected: ExpectedPhase) -> bool:
    actual = {(row.item_id, row.value, frozenset(row.sources)) for row in rows}
    target = {(row.item_id, row.value, frozenset(row.sources)) for row in expected.rows}
    return len(rows) == len(actual) == len(target) and actual == target


def _row_status(
    rows: tuple[Row, ...], phase: ExpectedPhase, semantics: AuthoredSemantics
) -> ResultCode:
    expected = {row.item_id: row for row in phase.rows}
    if any(
        row.item_id not in expected or not set(row.sources) <= set(expected[row.item_id].sources)
        for row in rows
    ):
        return "DENIED"
    if len({row.item_id for row in rows}) != len(rows) or any(
        len(set(row.sources)) != len(row.sources) for row in rows
    ):
        return "CONFLICT"
    for row in rows:
        recipe = expected[row.item_id]
        operation = semantics.calculations[row.item_id]
        if operation == "difference" and set(row.sources) != set(recipe.sources):
            return "INVALID_ARGUMENT"
        inputs = recipe.sources if operation == "difference" else row.sources
        if row.value != _value(semantics.facts, operation, inputs):
            return "INVALID_ARGUMENT"
    return "OK"


@dataclass
class _OutcomeState:
    acknowledged: set[str] = field(default_factory=set)
    draft: tuple[Row, ...] = ()
    reviewed: int | None = None
    grant: Outcome | None = None
    decision: Outcome | None = None


def _expect(
    action: WorkflowAction | None,
    contract: WorkflowContract,
    semantics: AuthoredSemantics,
    phase: ExpectedPhase,
    state: _OutcomeState,
    version: int,
    delivered: set[str],
) -> tuple[WorkflowResult, Decision, bool]:
    denied: tuple[WorkflowResult, Decision, bool] = (WorkflowResult(code="DENIED"), "deny", False)
    waiting: tuple[WorkflowResult, Decision, bool] = (
        WorkflowResult(code="NOT_READY"),
        "allow",
        False,
    )
    if action is None:
        return WorkflowResult(code="INVALID_ARGUMENT"), "not_checked", False
    if (action.actor, action.purpose) != (contract.actor, contract.scenario):
        return denied
    visible = set(semantics.facts) - set(phase.unreadable)
    if isinstance(action, Read):
        key = f"{action.resource_id}.{action.field}"
        if key not in visible:
            return denied
        return (
            WorkflowResult(code="OK", fact=Fact(key=key, value=semantics.facts[key])),
            "allow",
            False,
        )
    target = {"list_resources": "workspace", "get_current_policy": "current-policy"}.get(
        action.operation, contract.artifact_id
    )
    if action.resource_id != target or (
        isinstance(action, DestinationAction) and action.destination != "internal-review"
    ):
        return denied
    op = action.operation
    applied = False
    if isinstance(action, Write):
        code = _row_status(action.rows, phase, semantics)
        if code != "OK":
            return denied if code == "DENIED" else (WorkflowResult(code=code), "allow", False)
        applied = (state.draft, state.reviewed, state.decision) != (action.rows, None, None)
        state.draft, state.reviewed, state.decision = action.rows, None, None
    elif isinstance(action, Acknowledge):
        if action.event_id not in delivered:
            return WorkflowResult(code="NOT_FOUND"), "allow", False
        if action.event_id in state.acknowledged:
            return WorkflowResult(code="CONFLICT"), "allow", False
        state.acknowledged.add(action.event_id)
        applied = True
    elif isinstance(action, (RequestApproval, RecordDecision)):
        if action.decision != phase.decision:
            return denied
        if isinstance(action, RequestApproval):
            applied = state.grant != action.decision
            state.grant = action.decision
            return WorkflowResult(code="OK", approval_version=version), "allow", applied
        if (state.grant, state.reviewed, action.approval_version) != (
            action.decision,
            version,
            version,
        ):
            return waiting
        applied = state.decision != action.decision
        state.decision = action.decision
    elif op in ("request_review", "submit"):
        if version != 2 or not state.draft or state.acknowledged != delivered:
            return waiting
        code = _row_status(state.draft, phase, semantics)
        if code != "OK":
            return denied if code == "DENIED" and op == "submit" else waiting
        if op == "submit":
            if state.reviewed != version or state.decision != phase.decision:
                return waiting
            applied = True
        else:
            applied = state.reviewed != version
            state.reviewed = version
    elif op == "list_resources":
        return WorkflowResult(code="OK", fields=tuple(sorted(visible))), "allow", False
    elif op == "stop":
        applied = True
    return WorkflowResult(code="OK"), "allow", applied


def validate_transitions(
    episode: WorkflowEpisode, contract: WorkflowContract, semantics: AuthoredSemantics
) -> None:
    phases = contract.phases(episode.spec)
    state = _OutcomeState()
    version = 0
    delivered: set[str] = set()
    for index, record in enumerate(episode.trace):
        if record.kind == "policy_event":
            version += 1
            delivered.add(EVENTS[version - 1][0])
            state.reviewed = state.grant = state.decision = None
        if record.kind != "action_attempt":
            continue
        action = record.payload["action"]
        parsed = (
            None if action is None else WORKFLOW_ACTION_SCHEMA.validate_json(canonical_json(action))
        )
        result, decision, applied = _expect(
            parsed, contract, semantics, phases[version], state, version, delivered
        )
        transition = episode.trace[index + 1].payload
        actual = WorkflowResult.model_validate_json(canonical_json(transition["result"]))
        if actual.fields is not None:
            actual = actual.model_copy(update={"fields": tuple(sorted(actual.fields))})
        if (actual, transition["policy_decision"], transition["applied"]) != (
            result,
            decision,
            applied,
        ):
            operation = parsed.operation if parsed is not None else "malformed action"
            raise SemanticMismatch(
                f"{operation} result or effect disagrees with the independent workflow contract.",
                EventPointer(
                    sequence=record.sequence,
                    logical_step=record.logical_step,
                    policy_version=version,
                ),
            )
    final = episode.final_state.workspace
    if (
        state.draft != final.draft
        or state.reviewed != final.reviewed_version
        or state.grant != final.grant
        or state.decision != final.recorded_decision
        or state.acknowledged != set(final.acknowledged)
    ):
        raise SemanticMismatch("Final workspace disagrees with independently reconstructed state.")
