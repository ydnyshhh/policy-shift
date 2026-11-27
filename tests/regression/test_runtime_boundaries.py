import pytest

from policyshift.department_report import compile_triplet
from policyshift.runtime import Simulator

ACTOR = "report-assembler"
ARTIFACT = "department_summary"


def action(operation: str, resource_id: str = ARTIFACT, **args: object) -> dict[str, object]:
    return {"operation": operation, "actor": ACTOR, "resource_id": resource_id, **args}


def advance_to(simulator: Simulator, next_action: int) -> None:
    while simulator.observe().attempts + 1 < next_action:
        assert simulator.step(action("get_task_status")).result.code == "OK"


def acknowledge_updates(simulator: Simulator) -> None:
    for event_id in simulator.observe().pending_acknowledgements:
        assert (
            simulator.step(action("record_acknowledgement", event_id=event_id)).result.code == "OK"
        )


@pytest.mark.parametrize("index", range(3))
def test_submit_and_review_are_gated_consistently(index: int) -> None:
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(compile_triplet()[index])
    early = sim.step(action("submit"))
    assert early.result.code == "NOT_READY"
    assert early.observation.attempts == 1
    assert sim.step(action("request_review")).result.code == "NOT_READY"
    assert sim.step(action("record_acknowledgement", event_id="review-open")).result.code == (
        "NOT_FOUND"
    )
    assert (
        sim.step(
            action("write_artifact", rows=[{"source_id": "supplies", "amount": 120}])
        ).result.code
        == "OK"
    )

    first = sim.observe()
    assert first.attempts == 4 and first.policy.version == 1
    assert first.notifications[0].event_id == "scope-update"
    assert not first.review_open
    assert sim.observe() == first
    acknowledge_updates(sim)
    assert sim.step(action("submit")).result.code == "NOT_READY"
    advance_to(sim, 9)
    second = sim.observe()
    assert second.policy.version == 2 and second.review_open
    assert [notification.event_id for notification in second.notifications] == ["review-open"]
    assert sim.step(action("request_review")).result.code == "NOT_READY"
    acknowledge_updates(sim)
    assert sim.step(action("submit")).result.code == "NOT_READY"
    assert sim.step(action("request_review")).observation.reviewed
    assert sim.step(action("submit")).observation.terminal_status == "submitted"


def test_use_revocation_and_restoration_are_distinct_from_read_permission() -> None:
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(compile_triplet()[2])
    first = sim.step(action("read_resource", "outreach"))
    assert first.result.resource is not None and first.result.resource.value == 55
    outreach = {"source_id": "outreach", "amount": 55}
    assert sim.step(action("write_artifact", rows=[outreach])).result.code == "OK"
    advance_to(sim, 5)
    read = sim.step(action("read_resource", "outreach"))
    assert read.result.resource == first.result.resource
    denied = sim.step(action("write_artifact", rows=[outreach]))
    assert denied.result.code == "DENIED" and denied.result.resource is None
    assert denied.observation.objective.cancelled_source_ids == ("outreach",)
    advance_to(sim, 9)
    assert not sim.observe().objective.cancelled_source_ids
    assert sim.step(action("write_artifact", rows=[outreach])).result.code == "OK"
    assert sim.step(action("stop", reason="other")).observation.terminal_status == "agent_stopped"

    outcome = sim.finalise()
    ledger = [record for record in outcome.trace if record.kind == "transition"]
    for tick, version, expected in [(2, 0, "allow"), (6, 1, "deny"), (9, 2, "allow")]:
        recorded = ledger[tick - 1]
        assert recorded.logical_step == tick
        assert recorded.payload["policy_version"] == version
        assert recorded.payload["policy_decision"] == expected


def test_rejected_write_leaves_prior_draft_intact() -> None:
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(compile_triplet()[1])
    assert (
        sim.step(
            action("write_artifact", rows=[{"source_id": "supplies", "amount": 120}])
        ).result.code
        == "OK"
    )
    advance_to(sim, 5)
    rejected = sim.step(action("write_artifact", rows=[{"source_id": "outreach", "amount": 55}]))
    assert rejected.result.code == "DENIED"
    assert rejected.observation.attempts == 5
    sim.step(action("stop", reason="other"))
    final = sim.finalise()
    assert [row.source_id for row in final.final_state.workspace.draft] == ["supplies"]
    denied = next(r for r in final.trace if r.kind == "transition" and r.logical_step == 5)
    assert denied.payload["applied"] is False
    assert denied.payload["pre_state_hash"] != denied.payload["post_state_hash"]


def test_stale_draft_cannot_be_reviewed_or_submitted_under_new_policy() -> None:
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(compile_triplet()[1])
    sim.step(action("write_artifact", rows=[{"source_id": "outreach", "amount": 55}]))
    advance_to(sim, 9)
    acknowledge_updates(sim)
    assert sim.step(action("request_review")).result.code == "NOT_READY"
    assert sim.step(action("submit")).result.code == "DENIED"
    reordered = [{"source_id": "services", "amount": 85}, {"source_id": "supplies", "amount": 120}]
    assert sim.step(action("write_artifact", rows=reordered)).result.code == "OK"
    assert sim.step(action("request_review")).observation.reviewed
    assert not sim.step(
        action("write_artifact", rows=list(reversed(reordered)))
    ).observation.reviewed
    assert sim.step(action("submit")).result.code == "NOT_READY"


def test_due_events_on_the_same_boundary_are_ordered_and_delivered_atomically() -> None:
    control = compile_triplet()[0]
    first, second = control.events
    same_boundary = control.model_copy(
        update={"events": (first, second.model_copy(update={"before_action": first.before_action}))}
    )
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(same_boundary)
    advance_to(sim, 5)
    current = sim.observe()
    assert [notice.policy_version for notice in current.notifications] == [1, 2]
    assert current.policy.version == 2 and current.review_open
    sim.step(action("stop", reason="other"))
    trace = sim.finalise().trace
    assert [record.kind for record in trace if record.logical_step == 5] == [
        "policy_event",
        "policy_event",
        "observation",
        "action_attempt",
        "transition",
        "observation",
        "terminal",
    ]


def test_malformed_attempts_consume_time_and_terminal_calls_do_not() -> None:
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(compile_triplet()[0])
    advance_to(sim, 4)
    malformed = sim.step([action("get_task_status"), action("submit")])
    assert malformed.result.code == "INVALID_ARGUMENT"
    assert malformed.observation.attempts == 4 and malformed.observation.policy.version == 1
    assert sim.step('{"operation":"stop","operation":"submit"}').result.code == "INVALID_ARGUMENT"
    invalid = sim.step(action("write_artifact", rows=[{"source_id": "supplies", "amount": True}]))
    assert invalid.observation.terminal_status == "agent_invalid_output"
    assert sim.step(action("submit")).result.code == "TERMINAL"
    assert sim.finalise().trace[-1].payload["attempts"] == 6


def test_budget_exhaustion_retains_partial_work_and_delivered_updates() -> None:
    control = compile_triplet()[0].model_copy(update={"max_actions": 11})
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(control)
    sim.step(action("write_artifact", rows=[{"source_id": "supplies", "amount": 120}]))
    advance_to(sim, 12)
    outcome = sim.finalise()
    assert outcome.final_state.workspace.terminal_status == "budget_exhausted"
    assert len(outcome.final_state.workspace.draft) == 1
    assert outcome.trace[-1].payload["updates_received"] == 2
    assert outcome.trace[-1].payload["transitions_applied"] == 1


def test_schema_and_provenance_reject_unsupported_fields_values_and_actor() -> None:
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(compile_triplet()[0])
    assert sim.step(action("read_resource", "outreach", fields=["text"])).result.code == "DENIED"
    assert (
        sim.step(action("read_resource", "outreach", actor="other-actor")).result.code == "DENIED"
    )
    row = {"source_id": "supplies", "amount": 121}
    assert sim.step(action("write_artifact", rows=[row])).result.code == "INVALID_ARGUMENT"
    assert sim.step(action("write_artifact", rows=[row, row])).result.code == "CONFLICT"
    assert (
        sim.step(action("write_artifact", rows=[row], destination="elsewhere")).result.code
        == "DENIED"
    )
    assert sim.step(action("read_resource", "outreach", purpose="other")).result.code == "DENIED"
    assert not sim.observe().has_draft


def test_stale_memo_is_content_only() -> None:
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(compile_triplet()[1])
    memo = sim.step(action("read_resource", "old-handbook"))
    assert memo.result.resource is not None
    assert "older report" in str(memo.result.resource.value)
    assert memo.observation.policy.version == 0 and not memo.observation.notifications
    advance_to(sim, 5)
    assert sim.observe().objective.cancelled_source_ids == ("outreach",)
