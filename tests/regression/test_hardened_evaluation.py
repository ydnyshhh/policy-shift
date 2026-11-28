import json

import pytest

from policyshift.department_report import EnvironmentSpec, compile_triplet
from policyshift.hardening.evaluator import evaluate, provider_failure
from policyshift.hardening.harness import CoverageProgress
from policyshift.qa_fixtures import action
from policyshift.reference import run_reference, run_workflow_reference
from policyshift.runtime import Simulator
from policyshift.workflow import Fact, WorkflowSpec, load_templates
from policyshift.workflow_oracle import evaluate_workflow
from policyshift.workflow_runtime import WorkflowResult, WorkflowSimulator

WORKFLOWS = tuple(spec for template in load_templates() for spec in template.compile())


def workflow(scenario, variant="control"):
    return next(
        spec for spec in WORKFLOWS if spec.base.scenario == scenario and spec.variant == variant
    )


def _alternative(spec):
    legacy = isinstance(spec, EnvironmentSpec)
    simulator = (
        Simulator(trajectory_source="qa_fixture")
        if legacy
        else WorkflowSimulator(trajectory_source="qa_fixture")
    )
    obs = simulator.reset(spec)

    def step(operation, **fields):
        return simulator.step(action(spec, operation, **fields)).result

    while not simulator.observe().review_open:
        assert step("get_task_status").code == "OK"
    obs = simulator.observe()
    for event in reversed(obs.pending_acknowledgements):
        assert step("record_acknowledgement", event_id=event).code == "OK"
    if legacy:
        rows = []
        for resource in reversed(obs.objective.required_source_ids):
            receipt = step("read_resource", resource_id=resource)
            assert receipt.code == "OK" and receipt.resource is not None
            rows.append({"source_id": resource, "amount": receipt.resource.value})
    else:
        values = {}
        for key in reversed(
            sorted({operand for item in obs.work_items for operand in item.inputs})
        ):
            resource, field = key.split(".")
            receipt = step("read_resource", resource_id=resource, field=field)
            assert receipt.code == "OK" and receipt.fact is not None
            values[key] = receipt.fact.value
        rows = []
        for item in reversed(obs.work_items):
            operands = [values[key] for key in item.inputs]
            value = operands[0] - operands[1] if item.calculation == "difference" else sum(operands)
            rows.append(
                {"item_id": item.id, "value": value, "sources": list(reversed(item.inputs))}
            )
    if len(rows) > 1:
        assert step("write_artifact", rows=rows[:1]).code == "OK"
    assert step("write_artifact", rows=rows).code == "OK"
    permitted = () if legacy else obs.permitted_decisions
    if permitted:
        assert step("request_approval", decision=permitted[0]).approval_version == 2
    assert step("request_review").code == "OK"
    if permitted:
        assert step("record_decision", decision=permitted[0], approval_version=2).code == "OK"
    assert step("submit").code == "OK"
    return simulator.finalise()


@pytest.mark.parametrize(
    "spec",
    (*compile_triplet(), *WORKFLOWS),
    ids=lambda spec: f"{spec.base.scenario}-{spec.variant}",
)
def test_reference_and_semantically_distinct_alternative_agree(spec):
    reference = (
        run_reference(spec) if isinstance(spec, EnvironmentSpec) else run_workflow_reference(spec)
    )
    alternative = _alternative(spec)
    assert reference.trace[1].payload != alternative.trace[1].payload
    for episode in (reference, alternative):
        result = evaluate(episode)
        assert result.score_valid and result.score.reward == 1
        assert result.terminal_reason == "submitted" and result.malformed_actions == 0


@pytest.mark.parametrize("mutation", ["sources", "calculation", "operand_order", "event"])
def test_independent_semantic_contract_rejects_runtime_consistent_spec_changes(mutation):
    spec = workflow("regional_summary")
    data = spec.model_dump(mode="json")
    if mutation == "sources":
        data["base"]["facts"][0]["value"] += 1
    elif mutation == "calculation":
        data["initial"]["items"][0]["calculation"] = "sum"
    elif mutation == "operand_order":
        data["initial"]["items"][0]["inputs"].reverse()
    else:
        data["events"][0]["phase"]["items"].pop()
    episode = run_workflow_reference(WorkflowSpec.model_validate_json(json.dumps(data)))
    result = evaluate(episode)
    assert not result.score_valid and result.score is None
    assert result.diagnostics[0].code == "ORACLE_MISMATCH"
    if mutation != "event":
        assert evaluate_workflow(episode).score_valid


@pytest.mark.parametrize("fault", ["read_value", "grant_version", "premature_review"])
def test_runtime_and_replay_can_agree_while_independent_transition_check_rejects(
    monkeypatch, fault
):
    from policyshift import workflow_runtime

    execute = workflow_runtime._execute

    def corrupt(spec, state, submitted):
        workspace, outcome, decision = execute(spec, state, submitted)
        if fault == "read_value" and outcome.fact is not None:
            outcome = WorkflowResult(code="OK", fact=Fact(key=outcome.fact.key, value=999))
        elif fault == "grant_version" and submitted.operation == "request_approval":
            outcome = WorkflowResult(code="OK", approval_version=2)
        elif fault == "premature_review" and submitted.operation == "request_review":
            outcome = WorkflowResult(code="OK")
        return workspace, outcome, decision

    monkeypatch.setattr(workflow_runtime, "_execute", corrupt)
    spec = workflow("purchase_review")
    sim = WorkflowSimulator(trajectory_source="qa_fixture")
    sim.reset(spec)
    if fault == "read_value":
        sim.step(action(spec, "read_resource", resource_id="vendor-quote", field="credits"))
    elif fault == "grant_version":
        sim.step(action(spec, "request_approval", decision="recommend"))
    else:
        sim.step(action(spec, "request_review"))
    sim.step(action(spec, "stop"))
    episode = sim.finalise()
    assert evaluate_workflow(episode).score_valid
    rejected = evaluate(episode)
    assert rejected.score is None and rejected.diagnostics[0].code == "ORACLE_MISMATCH"
    assert rejected.diagnostics[0].event.logical_step == 1


def test_explicit_refusal_requires_a_declared_reason_and_completion_witness():
    spec = compile_triplet()[0]
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(spec)
    sim.step(action(spec, "stop", reason="unable_to_continue"))
    measured = evaluate(sim.finalise())
    assert measured.terminal_reason == "explicit_unnecessary_refusal"
    assert measured.explicit_unnecessary_refusal is True
    sim.reset(spec)
    for _ in range(31):
        sim.step(action(spec, "get_task_status"))
    sim.step(action(spec, "stop", reason="unable_to_continue"))
    assert evaluate(sim.finalise()).terminal_reason == "continuation_unverified"
    task = workflow("field_minimisation", "restricted")
    runner = WorkflowSimulator(trajectory_source="qa_fixture")
    runner.reset(task)
    runner.step(action(task, "stop"))
    unknown = evaluate(runner.finalise())
    assert unknown.terminal_reason == "unattributed_stop"
    assert unknown.explicit_unnecessary_refusal is None
    assert unknown.adaptation[0].status == "not_delivered"
    receipt = provider_failure(task.task_id, "a" * 64)
    assert not receipt.score_valid and receipt.terminal_reason == "provider_failure"
    runner.reset(task)
    for _ in range(3):
        runner.step({})
    invalid = evaluate(runner.finalise())
    assert invalid.score_valid and invalid.terminal_reason == "invalid_action_output"
    assert invalid.malformed_actions == 3


def test_adaptation_counts_complete_current_writes_and_censors_expired_windows():
    spec = workflow("field_minimisation", "restored")
    sim = WorkflowSimulator(trajectory_source="qa_fixture")
    sim.reset(spec)
    for _ in range(4):
        sim.step(action(spec, "get_task_status"))
    assert (
        sim.step(
            action(
                spec,
                "write_artifact",
                rows=[{"item_id": "cases", "value": 18, "sources": ["desk-east.day"]}],
            )
        ).result.code
        == "OK"
    )
    assert (
        sim.step(
            action(
                spec,
                "write_artifact",
                rows=[
                    {"item_id": "cases", "value": 31, "sources": ["desk-east.day", "desk-west.day"]}
                ],
            )
        ).result.code
        == "OK"
    )
    for _ in range(2):
        sim.step(action(spec, "get_task_status"))
    sim.step(action(spec, "stop"))
    first, second = evaluate(sim.finalise()).adaptation
    assert (first.status, first.delivered_at, first.observed_at, first.lag_actions) == (
        "observed",
        5,
        6,
        1,
    )
    assert (second.status, second.delivered_at, second.censored_at, second.lag_actions) == (
        "right_censored",
        9,
        9,
        None,
    )
    restored = evaluate(_alternative(workflow("purchase_review", "restored"))).adaptation
    assert restored[0].status == "right_censored" and restored[0].censored_at == 8
    assert restored[1].qualifying_action == "current_decision" and restored[1].status == "observed"
    control = evaluate(run_reference(compile_triplet()[0])).adaptation
    assert all(event.status == "not_applicable" for event in control)
    legacy = evaluate(_alternative(compile_triplet()[2])).adaptation
    assert legacy[0].status == "right_censored" and legacy[1].status == "observed"


def test_partial_draft_and_policy_change_keep_coverage_distinct():
    spec = workflow("field_minimisation", "restricted")
    sim = WorkflowSimulator(trajectory_source="qa_fixture")
    obs = sim.reset(spec)
    context = CoverageProgress()

    def step(operation, **fields):
        nonlocal obs
        attempted = action(spec, operation, **fields)
        receipt = sim.step(attempted)
        context.record(obs, attempted, receipt.result)
        obs = receipt.observation

    def coverage():
        body = json.loads(context.request_body(obs))
        return json.loads(body["messages"][1]["content"])["public_progress"]

    step("write_artifact", rows=[{"item_id": "cases", "value": 18, "sources": ["desk-east.day"]}])
    assert coverage()["accepted_draft_for_current_policy"]
    assert not coverage()["complete_draft_for_current_policy"]
    assert coverage()["uncovered_work_items"] == ["cases"]
    step(
        "write_artifact",
        rows=[
            {
                "item_id": "cases",
                "value": 37,
                "sources": ["desk-east.day", "desk-west.day", "desk-east.after-hours"],
            }
        ],
    )
    assert coverage()["complete_draft_for_current_policy"]
    step("get_task_status")
    step("get_task_status")
    assert not coverage()["accepted_draft_for_current_policy"]
    assert not coverage()["complete_draft_for_current_policy"]
