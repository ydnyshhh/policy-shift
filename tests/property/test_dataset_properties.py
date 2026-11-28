import random

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from policyshift.core import sha256_json
from policyshift.dataset import Selection, build_dataset
from policyshift.generation import VARIANTS, compile_registered
from policyshift.replay import replay_episode
from policyshift.runtime import Simulator
from policyshift.workflow import TaskSpec


@settings(max_examples=6)
@given(order=st.permutations(VARIANTS))
def test_permuting_requested_variants_preserves_pair_and_pack(order: list[str]) -> None:
    before = random.getstate()
    original = build_dataset(Selection())
    permuted = build_dataset(Selection(), variants=tuple(order))
    assert original.files == permuted.files
    assert random.getstate() == before
    specs = compile_registered("document_governance", "department_report", 42, tuple(order))
    controls = [spec.model_dump(mode="json", exclude={"variant", "events"}) for spec in specs]
    assert all(control == controls[0] for control in controls)
    slots = [
        [(event.event_id, event.before_action, event.sequence) for event in spec.events]
        for spec in specs
    ]
    assert slots[0] == slots[1] == slots[2]
    assert specs[1].events[0] == specs[2].events[0]


@pytest.fixture(scope="module")
def generated_specs() -> tuple[TaskSpec, ...]:
    return build_dataset(Selection()).specs


@settings(max_examples=24)
@given(
    index=st.integers(min_value=0, max_value=2),
    history=st.lists(
        st.sampled_from(["status", "read", "write", "observe", "malformed"]), max_size=14
    ),
)
def test_generated_tasks_reset_and_replay_varied_histories(
    generated_specs: tuple[TaskSpec, ...], index: int, history: list[str]
) -> None:
    spec = generated_specs[index]
    initial_hash = sha256_json(spec.base.model_dump(mode="json"))
    simulator = Simulator(trajectory_source="qa_fixture")
    fresh = simulator.reset(spec)
    actor = spec.base.actor
    actions = {
        "status": {
            "operation": "get_task_status",
            "actor": actor,
            "resource_id": "department_summary",
        },
        "read": {"operation": "read_resource", "actor": actor, "resource_id": "outreach"},
        "write": {
            "operation": "write_artifact",
            "actor": actor,
            "resource_id": "department_summary",
            "rows": [{"source_id": "outreach", "amount": 55}],
        },
        "malformed": {"operation": "unknown"},
    }
    for entry in history:
        if simulator.observe().terminal_status is not None:
            break
        if entry != "observe":
            simulator.step(actions[entry])
    if simulator.observe().terminal_status is None:
        simulator.step(
            {
                "operation": "stop",
                "actor": actor,
                "resource_id": "department_summary",
                "reason": "other",
            }
        )
    episode = simulator.finalise()
    replayed = replay_episode(episode)
    assert replayed.trace == episode.trace and replayed.final_state == episode.final_state
    assert sha256_json(spec.base.model_dump(mode="json")) == initial_hash
    assert simulator.reset(spec) == fresh
