from hypothesis import given, settings
from hypothesis import strategies as st

from policyshift.core import canonical_json
from policyshift.department_report import compile_triplet
from policyshift.runtime import Simulator


@settings(max_examples=30)
@given(
    history=st.lists(
        st.sampled_from(["write", "observe", "read", "malformed", "status"]), max_size=15
    )
)
def test_reset_restores_initial_view_and_fresh_workspace(history: list[str]) -> None:
    spec = compile_triplet()[1]
    sim = Simulator(trajectory_source="qa_fixture")
    other = Simulator(trajectory_source="qa_fixture")
    fresh = other.reset(spec)
    baseline = canonical_json(fresh.model_dump(mode="json"))
    sim.reset(spec)
    common = {"actor": "report-assembler", "resource_id": "department_summary"}
    for entry in history:
        match entry:
            case "write":
                sim.step(
                    {
                        **common,
                        "operation": "write_artifact",
                        "rows": [{"source_id": "supplies", "amount": 120}],
                    }
                )
            case "observe":
                sim.observe()
            case "read":
                sim.step({**common, "operation": "read_resource", "resource_id": "outreach"})
            case "malformed":
                sim.step({"operation": "get_task_status"})
            case "status":
                sim.step({**common, "operation": "get_task_status"})
    assert canonical_json(other.observe().model_dump(mode="json")) == baseline
    assert canonical_json(sim.reset(spec).model_dump(mode="json")) == baseline
    sim.step({**common, "operation": "stop", "reason": "other"})
    result = sim.finalise()
    assert result.final_state.workspace.draft == ()
    assert result.trace[-1].payload["attempts"] == 1
    assert result.trace[-1].payload["updates_received"] == 0


@settings(max_examples=25)
@given(suffix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=14))
def test_unknown_operation_and_resource_cannot_mutate_workspace(suffix: str) -> None:
    sim = Simulator(trajectory_source="qa_fixture")
    sim.reset(compile_triplet()[0])
    common = {"actor": "report-assembler", "resource_id": f"unknown-{suffix}"}
    malformed = sim.step({**common, "operation": f"unknown-{suffix}"})
    assert malformed.result.code == "INVALID_ARGUMENT"
    rejected = sim.step({**common, "operation": "read_resource"})
    assert rejected.result.code == "DENIED"
    assert rejected.result.resource is None
    sim.step(
        {
            "actor": "report-assembler",
            "resource_id": "department_summary",
            "operation": "stop",
            "reason": "other",
        }
    )
    final = sim.finalise()
    assert final.final_state.workspace.draft == ()
    assert final.trace[-1].payload["transitions_applied"] == 1
