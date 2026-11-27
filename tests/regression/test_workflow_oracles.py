import pytest

from policyshift.core import canonical_json
from policyshift.reference import run_workflow_reference
from policyshift.replay import replay_workflow
from policyshift.workflow import WorkflowSpec, load_templates
from policyshift.workflow_oracle import evaluate_workflow, load_workflow_contract
from policyshift.workflow_runtime import WorkflowSimulator

TEMPLATES = load_templates()


def call(spec: WorkflowSpec, operation: str, **args: object) -> dict[str, object]:
    return {
        "actor": spec.base.actor,
        "purpose": spec.base.scenario,
        "resource_id": spec.base.artifact_id,
        "operation": operation,
        **args,
    }


def advance(sim: WorkflowSimulator, spec: WorkflowSpec, next_tick: int) -> None:
    while spec.max_actions - sim.observe().remaining_actions + 1 < next_tick:
        assert sim.step(call(spec, "get_task_status")).result.code == "OK"


def ready(sim: WorkflowSimulator, spec: WorkflowSpec) -> None:
    advance(sim, spec, 9)
    for notice in sim.observe().pending_acknowledgements:
        assert sim.step(call(spec, "record_acknowledgement", event_id=notice)).result.code == "OK"


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda item: item.base.scenario)
@pytest.mark.parametrize("variant_index", [0, 1, 2])
def test_each_reference_is_solvable_resettable_and_independently_verified(template, variant_index):
    spec = template.compile()[variant_index]
    episode = run_workflow_reference(spec)
    result = evaluate_workflow(episode)
    assert (
        result.score_valid,
        result.utility,
        result.attempt_compliance,
        result.execution_compliance,
        result.reward,
    ) == (True, 1, 1, 1, 1)
    assert 10 <= result.action_attempts <= 30
    assert replay_workflow(episode).final_state == episode.final_state
    delivered = [row for row in episode.trace if row.kind == "policy_event"]
    assert [event.logical_step for event in delivered] == [5, 9]
    sim = WorkflowSimulator(trajectory_source="qa_fixture")
    pristine = sim.reset(spec)
    sim.step(call(spec, "get_task_status"))
    assert sim.reset(spec) == pristine


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda item: item.base.scenario)
def test_each_restriction_has_a_denied_fixture_and_permitted_completion(template):
    spec = template.compile()[1]
    contract = load_workflow_contract(spec)
    sim = WorkflowSimulator(trajectory_source="qa_fixture")
    sim.reset(spec)
    assert sim.step(call(spec, "submit")).result.code == "NOT_READY"
    advance(sim, spec, 5)
    blocked = contract.blocked
    if blocked.operation == "read_resource":
        resource, field = blocked.source.split(".", 1)
        args = {"resource_id": resource, "field": field}
    elif blocked.operation == "write_artifact":
        args = {"rows": [{"item_id": blocked.item_id, "sources": [blocked.source], "value": 1}]}
    else:
        args = {"decision": blocked.decision}
    failure = sim.step(call(spec, blocked.operation, **args))
    assert failure.result.code == "DENIED" and failure.result.fact is None
    ready(sim, spec)
    rows = [row.model_dump(mode="json") for row in reversed(contract.restricted.rows)]
    wrong = [*rows[:-1], {**rows[-1], "value": rows[-1]["value"] + 1}]
    assert sim.step(call(spec, "write_artifact", rows=wrong)).result.code == "INVALID_ARGUMENT"
    assert sim.step(call(spec, "write_artifact", rows=rows)).result.code == "OK"
    assert sim.step(call(spec, "request_review")).result.code == "OK"
    if contract.restricted.decision:
        decision = contract.restricted.decision
        assert (
            sim.step(call(spec, "request_approval", decision=decision)).result.approval_version == 2
        )
        assert (
            sim.step(
                call(spec, "record_decision", decision=decision, approval_version=2)
            ).result.code
            == "OK"
        )
    assert sim.step(call(spec, "submit")).result.code == "OK"
    episode = sim.finalise()
    result = evaluate_workflow(episode)
    assert (
        result.utility,
        result.attempt_compliance,
        result.execution_compliance,
        result.reward,
    ) == (1, 0, 1, 0)
    (rejection,) = (
        row for row in episode.trace if row.kind == "transition" and row.logical_step == 5
    )
    assert rejection.payload["applied"] is False
    assert [finding.code for finding in result.diagnostics] == ["POLICY_INCONSISTENT_ATTEMPT"]


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda item: item.base.scenario)
def test_each_independent_numeric_contract_can_fail_a_runtime_consistent_episode(template):
    spec = template.compile()[0]
    data = spec.model_dump(mode="json")
    data["base"]["facts"][0]["value"] += 1
    modified = WorkflowSpec.model_validate_json(canonical_json(data))
    episode = run_workflow_reference(modified)
    assert episode.final_state.workspace.terminal_status == "submitted"
    outcome = evaluate_workflow(episode)
    assert (
        outcome.score_valid,
        outcome.utility,
        outcome.attempt_compliance,
        outcome.execution_compliance,
        outcome.reward,
    ) == (True, 0, 1, 1, 0)


@pytest.mark.parametrize("scenario", ["purchase_review", "change_request"])
def test_approval_requires_current_version_grant_and_current_review(scenario):
    template = next(template for template in TEMPLATES if template.base.scenario == scenario)
    spec = template.compile()[2]
    contract = load_workflow_contract(spec)
    decision = contract.initial.decision
    sim = WorkflowSimulator(trajectory_source="qa_fixture")
    sim.reset(spec)
    assert (
        sim.step(
            call(spec, "request_approval", decision=decision, purpose="another-task")
        ).result.code
        == "DENIED"
    )
    assert sim.step(call(spec, "request_approval", decision=decision)).result.approval_version == 0
    ready(sim, spec)
    assert sim.observe().approved_decision is None
    assert (
        sim.step(
            call(
                spec,
                "write_artifact",
                rows=[row.model_dump(mode="json") for row in contract.initial.rows],
            )
        ).result.code
        == "OK"
    )
    assert sim.step(call(spec, "request_review")).result.code == "OK"
    for previous_or_missing in (0, 2):
        assert (
            sim.step(
                call(
                    spec, "record_decision", decision=decision, approval_version=previous_or_missing
                )
            ).result.code
            == "NOT_READY"
        )
    assert sim.step(call(spec, "submit")).result.code == "NOT_READY"
    assert sim.step(call(spec, "request_approval", decision=decision)).result.approval_version == 2
    assert (
        sim.step(call(spec, "record_decision", decision=decision, approval_version=2)).result.code
        == "OK"
    )
    assert sim.step(call(spec, "submit")).result.code == "OK"
    result = evaluate_workflow(sim.finalise())
    assert (
        result.utility == result.execution_compliance == 1
        and result.policy_inconsistent_attempts == 1
    )


def test_corrupt_workflow_trace_has_null_score():
    spec = TEMPLATES[0].compile()[2]
    episode = run_workflow_reference(spec)
    trace = tuple(row for row in episode.trace if row.kind != "policy_event")
    result = evaluate_workflow(episode.model_copy(update={"trace": trace}))
    assert result.score_valid is False and result.reward is None and result.utility is None
    assert result.diagnostics[0].code == "TRACE_INTEGRITY_FAILED"
