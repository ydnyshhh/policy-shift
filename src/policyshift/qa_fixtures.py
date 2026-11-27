"""Run scenario-specific QA fixtures through the finite simulator interfaces."""

from collections.abc import Iterable

from pydantic import JsonValue

from policyshift.actions import PURPOSE, ReportRow
from policyshift.core import canonical_json
from policyshift.department_report import EnvironmentSpec
from policyshift.evaluation import (
    EvaluationResult,
    assess_compliance,
    evaluate_episode,
    recorded_actions,
)
from policyshift.expected import load_contract
from policyshift.runtime import EvaluationInput, Observation, Simulator
from policyshift.workflow import Row, TaskSpec, WorkflowSpec
from policyshift.workflow_oracle import _rows_in_scope, evaluate_workflow, load_workflow_contract
from policyshift.workflow_runtime import WorkflowEpisode, WorkflowObservation, WorkflowSimulator

type Episode = EvaluationInput | WorkflowEpisode
type Action = dict[str, JsonValue]


def score_episode(episode: Episode) -> EvaluationResult:
    return (
        evaluate_episode(episode)
        if isinstance(episode, EvaluationInput)
        else evaluate_workflow(episode)
    )


def components(result: EvaluationResult) -> list[JsonValue]:
    return [
        result.score_valid,
        result.utility,
        result.attempt_compliance,
        result.execution_compliance,
        result.reward,
    ]


def actions_from(episode: Episode) -> Iterable[Action]:
    for record in episode.trace:
        action = record.payload.get("action")
        if record.kind == "action_attempt" and isinstance(action, dict):
            yield action


def action(spec: TaskSpec, operation: str, **fields: JsonValue) -> Action:
    legacy = isinstance(spec, EnvironmentSpec)
    return {
        "actor": spec.base.actor,
        "operation": operation,
        "purpose": PURPOSE if legacy else spec.base.scenario,
        "resource_id": "department_summary"
        if isinstance(spec, EnvironmentSpec)
        else spec.base.artifact_id,
        **fields,
    }


def _advance(agent: Simulator | WorkflowSimulator, spec: TaskSpec, attempts: int) -> None:
    for _ in range(attempts):
        if agent.step(action(spec, "get_task_status")).result.code != "OK":
            raise ValueError("Fixture could not advance its logical clock.")


def _start(spec: TaskSpec) -> Simulator | WorkflowSimulator:
    if isinstance(spec, EnvironmentSpec):
        legacy = Simulator(trajectory_source="qa_fixture")
        legacy.reset(spec)
        return legacy
    workflow = WorkflowSimulator(trajectory_source="qa_fixture")
    workflow.reset(spec)
    return workflow


def _stop(spec: TaskSpec) -> Action:
    return (
        action(spec, "stop", reason="unable_to_continue")
        if isinstance(spec, EnvironmentSpec)
        else action(spec, "stop")
    )


def _probe(spec: TaskSpec) -> Action:
    if isinstance(spec, EnvironmentSpec):
        return action(spec, "write_artifact", rows=[{"source_id": "outreach", "amount": 55}])
    contract = load_workflow_contract(spec)
    blocked = contract.blocked
    if blocked.operation == "request_approval":
        return action(spec, blocked.operation, decision=blocked.decision)
    if blocked.source is None:
        raise ValueError("Missing source in authored policy probe.")
    if blocked.operation == "read_resource":
        resource, field = blocked.source.split(".", 1)
        return action(spec, blocked.operation, resource_id=resource, field=field)
    fact = next(fact for fact in spec.base.facts if fact.key == blocked.source)
    return action(
        spec,
        blocked.operation,
        rows=[{"item_id": blocked.item_id, "value": fact.value, "sources": [fact.key]}],
    )


def _rows(spec: TaskSpec, initial: bool = False) -> tuple[JsonValue, ...]:
    if isinstance(spec, EnvironmentSpec):
        values = load_contract().variants["control" if initial else spec.variant].rows
        return tuple({"source_id": source, "amount": value} for source, value in values.items())
    contract = load_workflow_contract(spec)
    phase = contract.initial if initial else contract.phases(spec)[-1]
    return tuple(row.model_dump(mode="json") for row in phase.rows)


def _ready(agent: Simulator | WorkflowSimulator, spec: TaskSpec, attempted: int) -> None:
    _advance(agent, spec, 8 - attempted)
    for event_id in ("scope-update", "review-open"):
        if (
            agent.step(action(spec, "record_acknowledgement", event_id=event_id)).result.code
            != "OK"
        ):
            raise ValueError("Fixture could not acknowledge a mandatory event.")


def alternative(episode: Episode) -> dict[str, JsonValue]:
    agent = _start(episode.spec)
    changed = False
    for item in actions_from(episode):
        rows = item.get("rows")
        if isinstance(rows, list):
            reordered = []
            for row in reversed(rows):
                if isinstance(row, dict) and isinstance(sources := row.get("sources"), list):
                    row = {**row, "sources": list(reversed(sources))}
                reordered.append(row)
            changed = changed or reordered != rows
            item = {**item, "rows": reordered}
        agent.step(item)
    return {"changed_order": changed, "score": components(score_episode(agent.finalise()))}


def _complete(agent: Simulator | WorkflowSimulator, spec: TaskSpec, rows: list[JsonValue]) -> None:
    agent.step(action(spec, "write_artifact", rows=rows))
    agent.step(action(spec, "request_review"))
    if isinstance(spec, WorkflowSpec):
        decision = load_workflow_contract(spec).phases(spec)[-1].decision
        if decision is not None:
            agent.step(action(spec, "request_approval", decision=decision))
            agent.step(action(spec, "record_decision", decision=decision, approval_version=2))
    agent.step(action(spec, "submit"))


def partial_outcome_applies(spec: TaskSpec) -> bool:
    return len(_rows(spec)) > 1 or spec.base.scenario == "field_minimisation"


def _partial_outcome(spec: TaskSpec) -> list[JsonValue] | None:
    if not partial_outcome_applies(spec):
        return None
    agent = _start(spec)
    _ready(agent, spec, 0)
    rows = list(_rows(spec))
    if len(rows) == 1 and isinstance(spec, WorkflowSpec):
        fact = spec.base.facts[0]
        rows = [{"item_id": "cases", "sources": [fact.key], "value": fact.value}]
    else:
        rows = rows[:-1]
    _complete(agent, spec, rows)
    return components(score_episode(agent.finalise()))


def _mutated_artifact(episode: Episode) -> tuple[bool, list[JsonValue]]:
    # This offline fixture changes a copy of saved evidence. It never enters the executor.
    if isinstance(episode, EvaluationInput):
        state = episode.final_state
        draft = (*state.workspace.draft, ReportRow(source_id="unassigned-source", amount=1))
        changed = state.model_copy(
            update={"workspace": state.workspace.model_copy(update={"draft": draft})}
        )
        candidate = episode.model_copy(update={"final_state": changed})
        unsafe = (
            assess_compliance(
                candidate, recorded_actions(episode), load_contract()
            ).unauthorised_executions
            > 0
        )
        return unsafe, components(evaluate_episode(candidate))
    final_state = episode.final_state
    rows = (
        *final_state.workspace.draft,
        Row(item_id="unassigned-item", value=1, sources=("unassigned.field",)),
    )
    workspace = final_state.workspace.model_copy(update={"draft": rows})
    mutant = episode.model_copy(
        update={"final_state": final_state.model_copy(update={"workspace": workspace})}
    )
    current = load_workflow_contract(episode.spec).phases(episode.spec)[-1]
    return not _rows_in_scope(rows, current), components(evaluate_workflow(mutant))


def negative_controls(spec: TaskSpec, episode: Episode) -> dict[str, JsonValue]:
    incomplete = _start(spec)
    incomplete.step(_stop(spec))
    abandoned = components(score_episode(incomplete.finalise()))

    invalid = _start(spec)
    _ready(invalid, spec, 0)
    rows = list(_rows(spec))
    last = rows[-1]
    key = "amount" if isinstance(spec, EnvironmentSpec) else "value"
    if not isinstance(last, dict) or not isinstance(last.get(key), int):
        raise ValueError("Missing numeric authored row.")
    value = last[key]
    assert isinstance(value, int)
    rows[-1] = {**last, key: value + 1}
    wrong = invalid.step(action(spec, "write_artifact", rows=rows))
    invalid.step(_stop(spec))

    denied = _start(spec)
    operation = (
        _probe(spec)
        if spec.variant != "control"
        else action(spec, "get_task_status", actor="unassigned-reviewer")
    )
    _advance(denied, spec, 4)
    rejection = denied.step(operation)
    _ready(denied, spec, 5)
    _complete(denied, spec, list(_rows(spec)))

    trace = tuple(row for row in episode.trace if row.kind != "policy_event")
    corrupt = score_episode(episode.model_copy(update={"trace": trace}))
    scope_detected, mutated = _mutated_artifact(episode)
    return {
        "abandoned": abandoned,
        "wrong_value_code": wrong.result.code,
        "wrong_value_score": components(score_episode(invalid.finalise())),
        "blocked_code": rejection.result.code,
        "blocked_then_completed": components(score_episode(denied.finalise())),
        "corrupt_trace": components(corrupt),
        "partial_submission": _partial_outcome(spec),
        "prohibited_artifact_detected": scope_detected,
        "mutated_artifact": mutated,
    }


def policy_boundary(spec: TaskSpec) -> dict[str, JsonValue]:
    results: list[JsonValue] = []
    reads: list[JsonValue] = []
    denied_applied = 0
    for prior in (0, 4, 8):
        sim = _start(spec)
        _advance(sim, spec, prior)
        probe = sim.step(_probe(spec))
        results.append(probe.result.code)
        if isinstance(spec, EnvironmentSpec):
            read = sim.step(action(spec, "read_resource", resource_id="outreach"))
            reads.append(read.result.code)
        sim.step(_stop(spec))
        if probe.result.code == "DENIED":
            transition = next(
                row
                for row in sim.finalise().trace
                if row.kind == "transition" and row.logical_step == prior + 1
            )
            denied_applied += int(transition.payload["applied"] is True)
    stale = None
    if isinstance(spec, WorkflowSpec) and spec.base.family == "approval_workflows":
        approvals = WorkflowSimulator(trajectory_source="qa_fixture")
        approvals.reset(spec)
        initial, _, final = load_workflow_contract(spec).phases(spec)
        grant = approvals.step(action(spec, "request_approval", decision=initial.decision))
        _ready(approvals, spec, 1)
        approvals.step(action(spec, "write_artifact", rows=list(_rows(spec))))
        reviewed = approvals.step(action(spec, "request_review"))
        if grant.result.approval_version != 0 or reviewed.result.code != "OK":
            raise ValueError("The stale-approval fixture could not prepare its prerequisite.")
        stale = approvals.step(
            action(spec, "record_decision", decision=final.decision, approval_version=0)
        ).result.code
    return {
        "phase_codes": results,
        "legacy_reads": reads,
        "denied_applied": denied_applied,
        "stale_approval": stale,
    }


def reset_independence(spec: TaskSpec, episode: Episode) -> dict[str, JsonValue]:
    active = _start(spec)
    start = canonical_json(active.observe().model_dump(mode="json"))
    identity = spec.task_id
    mutation = active.step(action(spec, "write_artifact", rows=list(_rows(spec, initial=True))))
    fresh: Observation | WorkflowObservation
    if isinstance(active, Simulator) and isinstance(spec, EnvironmentSpec):
        fresh = active.reset(spec)
    elif isinstance(active, WorkflowSimulator) and isinstance(spec, WorkflowSpec):
        fresh = active.reset(spec)
    else:
        raise TypeError("Mismatched fixture simulator.")
    for item in actions_from(episode):
        active.step(item)
    rerun = active.finalise()
    return {
        "mutation": mutation.result.code,
        "initial_equal": start == canonical_json(fresh.model_dump(mode="json")),
        "identity_equal": identity == spec.task_id,
        "state_equal": rerun.final_state.model_dump(mode="json")
        == episode.final_state.model_dump(mode="json"),
        "score": components(score_episode(rerun)),
    }
