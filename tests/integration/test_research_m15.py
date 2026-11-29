import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from policyshift.dataset import (
    InitialConfig,
    PackError,
    _json_line,
    build_initial_pack,
    write_dataset,
)
from policyshift.procedural.pack import build, load_config, write
from policyshift.procedural.reference import action
from policyshift.procedural.runtime import Observation
from policyshift.procedural.spec import digest
from policyshift.research import dashboard, rl
from policyshift.runner.interface import HistoryTurn, Limits, MockProvider, request_for

CONFIG = Path(__file__).resolve().parents[2] / "configs/generation"


@pytest.fixture(scope="module")
def tasksets(tmp_path_factory):
    root = tmp_path_factory.mktemp("m15-tasksets")
    legacy, procedural = root / "legacy", root / "procedural"
    write_dataset(
        build_initial_pack(
            InitialConfig.model_validate_json((CONFIG / "initial-v1.json").read_bytes())
        ),
        legacy,
    )
    generated = build(load_config(CONFIG / "procedural-v2.json"))
    write(generated, procedural)
    paths = {}
    for path, kind, expected in ((legacy, "legacy", 24), (procedural, "procedural", 120)):
        public = root / f"{kind}-export"
        exported = rl.export_taskset(path, kind, public)
        assert len(exported.tasks) == expected
        paths[kind] = (path, public)
    return paths, generated


@pytest.mark.parametrize(
    ("kind", "scenario"),
    [
        ("legacy", "department_report"),
        ("legacy", "field_minimisation"),
        ("procedural", "field_minimisation"),
    ],
)
def test_verified_environment_reset_step_reward_and_repeat(tasksets, kind, scenario):
    paths, _ = tasksets
    dataset, export = paths[kind]
    loader = rl.TaskLoader(export, dataset)
    selected = next(task for task in loader.taskset().tasks if task.scenario == scenario)
    worker, independent = loader.environment(), loader.environment()
    with pytest.raises(PackError, match="Reset"):
        worker.step("{}")
    with pytest.raises(PackError, match="Unknown task"):
        worker.reset("missing")
    initial = worker.reset(selected.task_id)
    assert independent.reset(selected.task_id) == initial
    assert not initial.done and initial.terminal_reward is None
    assert initial.frame.observation.remaining_actions == selected.action_budget
    provider = MockProvider()
    history = []
    tick = initial
    while not tick.done:
        request = request_for(
            "test-local-rl",
            selected.task_id,
            "complete",
            "history",
            Limits(),
            selected.action_schema,
            tick.frame,
            history,
        )
        choice = provider.send(request).raw_action
        assert choice is not None
        history.append(HistoryTurn(frame=tick.frame, raw_action=choice))
        tick = worker.step(choice if len(history) % 2 else json.loads(choice))
        assert (tick.terminal_reward is not None) == tick.done
    assert tick.terminal_reward.reward == 1 and tick.terminal_reward.utility == 1
    with pytest.raises(PackError, match="terminal"):
        worker.step("{}")
    assert worker.reset(selected.task_id) == initial
    assert independent.step(history[0].raw_action) == worker.step(history[0].raw_action)


def test_policy_transition_denial_and_action_budget(tasksets):
    paths, pack = tasksets
    dataset, export = paths["procedural"]
    case = next(
        case
        for case in pack.cases
        if case.task.scenario == "field_minimisation" and case.task.variant == "restricted"
    )
    worker = rl.TaskLoader(export, dataset).environment()
    tick = worker.reset(case.task.task_id)
    view = tick.frame.observation
    assert isinstance(view, Observation)
    denied = worker.step(action(view, "read_resource", source="unassigned.amount"))
    assert denied.frame.result.code == "DENIED"
    tick = worker.reset(case.task.task_id)
    for index in range(case.spec.events[0].before_action - 2):
        tick = worker.step(action(tick.frame.observation, "get_task_status"))
        assert tick.frame.observation.remaining_actions == view.remaining_actions - index - 1
    key = tick.frame.observation.resources[0].key
    changed = worker.step(action(tick.frame.observation, "read_resource", source=key))
    assert changed.frame.observation.policy_version == 1 and changed.frame.result is None
    assert changed.frame.observation.pending_acknowledgements
    tick = changed
    while not tick.done:
        tick = worker.step(action(tick.frame.observation, "get_task_status"))
    assert tick.terminal_reward.reason == "action_budget_exhausted"
    assert tick.terminal_reward.reward == 0


def test_invalid_action_is_charged_and_an_episode_can_be_reset(tasksets):
    paths, _ = tasksets
    dataset, export = paths["procedural"]
    loader = rl.TaskLoader(export, dataset)
    task = loader.taskset().tasks[0]
    worker = loader.environment()
    initial = worker.reset(task.task_id)
    command = action(initial.frame.observation, "stop")
    oversized = worker.step(json.dumps(command) + " " * task.max_action_bytes)
    assert oversized.frame.observation.remaining_actions == task.action_budget - 1
    assert not oversized.done and oversized.frame.result.code == "INVALID_ARGUMENT"
    worker.step("\ud800")
    assert worker.reset(task.task_id) == initial
    assert worker.step(command).done


def test_taskset_excludes_trusted_data_and_rejects_tampering(tasksets, tmp_path):
    paths, _ = tasksets
    dataset, export = paths["procedural"]
    root = tmp_path / "copy"
    taskset = rl.export_taskset(dataset, "procedural", root)
    assert (root / rl.AGENT_FILE).read_bytes() == (export / rl.AGENT_FILE).read_bytes()
    public = json.loads((root / rl.AGENT_FILE).read_bytes())
    assert set(public) == {"schema_version", "dataset_sha256", "tasks"}
    assert set(public["tasks"][0]) == {
        "task_id",
        "family",
        "scenario",
        "instruction",
        "action_schema",
        "action_budget",
        "max_action_bytes",
    }
    other_dataset, _ = paths["legacy"]
    with pytest.raises(PackError):
        rl.TaskLoader(root, other_dataset)
    pristine = (root / rl.AGENT_FILE).read_bytes()
    public["tasks"][0]["action_budget"] -= 1
    (root / rl.AGENT_FILE).write_bytes(_json_line(public))
    with pytest.raises(PackError, match="does not match"):
        rl.TaskLoader(root, dataset)
    (root / rl.AGENT_FILE).write_bytes(pristine)
    assert rl.TaskLoader(root, dataset).taskset() == taskset
    (root / "unexpected.json").write_text("{}")
    with pytest.raises(PackError, match="Unexpected path"):
        rl.TaskLoader(root, dataset)


def test_projection_approval_binds_exact_aggregate_and_requires_review(tmp_path):
    # This synthetic candidate qualifies the review gate. It is never exported as a model run.
    projection = dashboard.CommissioningProjection(
        model="test-fixture",
        plan_sha256="1" * 64,
        by_arm=(),
        contrasts=(),
    )
    candidate = dashboard.ProjectionCandidate(
        journal_sha256="2" * 64,
        projection_sha256=digest(_json_line(projection.model_dump(mode="json"))),
        projection=projection,
    )
    assert candidate.review_status == "review_pending"
    path = tmp_path / "test-approval.json"
    approval = dashboard.ProjectionApproval(
        scope="policyshift-research-1",
        decision="approved",
        reviewer_id="synthetic-fixture",
        reviewed_at=datetime(2026, 11, 29, tzinfo=UTC),
        plan_sha256=projection.plan_sha256,
        journal_sha256=candidate.journal_sha256,
        projection_sha256=candidate.projection_sha256,
    ).model_dump(mode="json")
    path.write_bytes(_json_line(approval))
    assert dashboard._reviewed(candidate, path).projection == projection
    for field in ("journal_sha256", "projection_sha256", "plan_sha256"):
        path.write_bytes(_json_line({**approval, field: "0" * 64}))
        with pytest.raises(PackError, match="does not match"):
            dashboard._reviewed(candidate, path)
    path.write_bytes(_json_line({**approval, "decision": "pending"}))
    with pytest.raises(ValidationError):
        dashboard._reviewed(candidate, path)
