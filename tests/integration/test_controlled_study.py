import json
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from policyshift.core import canonical_json
from policyshift.dataset import PackError, _json_line
from policyshift.procedural.pack import build, load_config, receipts, write
from policyshift.procedural.reference import action
from policyshift.procedural.spec import VARIANTS
from policyshift.runner.environment import Environment, load_tasks
from policyshift.runner.plan import Qualification
from policyshift.study.harness import Turn, public_frame, render
from policyshift.study.offline import execute, quote_fits, verify
from policyshift.study.plan import ARMS, _build
from policyshift.study.wire import InputLimit, decode_action, encode_request

CONFIG = Path(__file__).resolve().parents[2] / "configs/generation/procedural-v2.json"
ROUTE_FIXTURE = {
    "retrieved_date": "2026-11-28",
    "catalog_url": "https://openrouter.ai/api/v1/models/moonshotai/kimi-k3/endpoints",
    "zero_data_retention_catalog_url": "https://openrouter.ai/api/v1/endpoints/zdr",
    "model": "moonshotai/kimi-k3",
    "provider_slug": "wafer/us",
    "upstream_model": "moonshotai/kimi-k3-20260715",
    "context_tokens": 1048576,
    "endpoint_completion_limit": 943718,
    "ready": True,
    "structured_outputs": True,
    "zero_data_retention": True,
    "pricing_usd_per_token": {
        "prompt": "0.000000276",
        "completion": "0.0000096",
        "input_cache_read": "0.00000013",
    },
}


@pytest.fixture(scope="module")
def task_pack(tmp_path_factory):
    dataset = tmp_path_factory.mktemp("controlled-study") / "dataset"
    write(build(load_config(CONFIG)), dataset)
    return load_tasks(dataset, "procedural")


@pytest.fixture(scope="module")
def design(task_pack):
    dataset_hash, tasks = task_pack
    qualification = Qualification(summary_sha256="0" * 64, receipts_passed=1560)
    plan = _build(dataset_hash, tasks, qualification, _json_line(ROUTE_FIXTURE))
    return plan, {task.task_id: task for task in tasks}


def _task(tasks, scenario, variant):
    return next(
        task
        for task in tasks.values()
        if task.scenario == scenario and task.variant == variant and task.seed == 120307
    )


def _step(env, history, operation, **fields):
    view = env.frame.observation
    raw = canonical_json(action(view, operation, **fields)).decode()
    history.append(Turn(frame=public_frame(env.frame, history), raw_action=raw))
    return env.step(raw)


def test_frozen_matrix_same_tasks_and_balanced_order(design):
    plan, _ = design
    cells = plan.assignments
    assert len(cells) == len({cell.assignment.id for cell in cells}) == 36
    assert len({cell.assignment.task_id for cell in cells}) == 12
    assert Counter(cell.arm for cell in cells) == dict.fromkeys(ARMS, 12)
    assert {cell.stage for cell in cells[:9]} == {"commissioning"}
    assert {cell.stage for cell in cells[9:]} == {"remaining"}
    assert {cell.assignment.action_cap for cell in cells} == {64}
    assert len({cell.assignment.action_schema_sha256 for cell in cells}) == 1
    grouped = defaultdict(list)
    by_world = defaultdict(list)
    for cell in cells:
        grouped[cell.assignment.task_id].append(cell)
        by_world[cell.assignment.pair_id].append(cell)
    assert len(by_world) == 4
    for rows in grouped.values():
        assert {cell.arm for cell in rows} == set(ARMS)
        assert {cell.arm_position for cell in rows} == {1, 2, 3}
        assert len({cell.assignment.variant for cell in rows}) == 1
    for rows in by_world.values():
        assert {cell.assignment.variant for cell in rows} == set(VARIANTS)
        for position in (1, 2, 3):
            assert {cell.arm for cell in rows if cell.arm_position == position} == set(ARMS)
    assert plan.budget.approved_usd_micros == 0 and plan.review_status == "review_pending"
    assert plan.budget.historical_reserve_per_request_usd_micros == 309068
    assert plan.budget.historical_commissioning_envelope_usd_micros == 309068 * 576
    assert plan.budget.historical_full_envelope_usd_micros == 309068 * 2304


def test_frozen_route_validation_is_historical_not_unchecked_pricing(task_pack):
    dataset_hash, tasks = task_pack
    changed = {**ROUTE_FIXTURE, "pricing_usd_per_token": {"prompt": "1"}}
    with pytest.raises(PackError, match="historical planning baseline"):
        _build(
            dataset_hash,
            tasks,
            Qualification(summary_sha256="0" * 64, receipts_passed=1560),
            _json_line(changed),
        )


def test_renderers_share_the_same_prompt_and_route_and_expose_only_public_inputs(design):
    plan, tasks = design
    env = Environment(_task(tasks, "field_minimisation", "restricted"), "fixture")
    history = []
    view = env.frame.observation
    _step(env, history, "read_resource", source=view.items[0].inputs[0])
    wires = [
        json.loads(encode_request(plan.route, plan.settings, render(arm, env.frame, history)))
        for arm in ARMS
    ]
    assert all(
        {key: val for key, val in wire.items() if key != "messages"}
        == {key: val for key, val in wires[0].items() if key != "messages"}
        for wire in wires
    )
    assert all(wire["messages"][0] == wires[0]["messages"][0] for wire in wires)
    minimal, full_history, progress = [json.loads(wire["messages"][1]["content"]) for wire in wires]
    assert minimal["current"] == full_history["current"] == progress["current"]
    assert set(minimal) == {"current"}
    assert set(full_history) == {"current", "history"}
    assert set(progress) == {"current", "progress"}
    assert set(minimal["current"]["observation"]) == set(type(view).model_fields)
    assert all(
        secret not in wire["messages"][1]["content"]
        for secret in ('"expected_phases"', '"events"', '"assignment_id"', '"variant"')
        for wire in wires
    )
    assert wires[0]["provider"]["only"] == ["wafer/us"]
    assert wires[0]["provider"]["allow_fallbacks"] is False
    assert wires[0]["response_format"]["json_schema"]["strict"] is True


def test_progress_drops_stale_read_on_policy_boundary(design):
    _, tasks = design
    task = _task(tasks, "field_minimisation", "restricted")
    env = Environment(task, "fixture")
    event = task.spec.events[0]
    source = event.scope.hidden[0]
    history = []
    _step(env, history, "read_resource", source=source)
    before = render("structured_progress", env.frame, history)
    assert source in before.progress.read_facts
    while len(history) < event.before_action - 2:
        _step(env, history, "get_task_status")
    frame = _step(env, history, "read_resource", source=source)
    assert frame.result.fact.key == source and frame.observation.policy_version == 1
    progress = render("structured_progress", env.frame, history)
    assert progress.current.last_result is None
    assert not progress.progress.read_facts and not progress.progress.complete_current_draft
    assert source not in progress.progress.missing_required_reads
    assert any(
        turn.frame.last_result
        and turn.frame.last_result.fact
        and turn.frame.last_result.fact.key == source
        for turn in render("history", env.frame, history).history
    )


def test_progress_distinguishes_accepted_partial_and_complete_draft(design):
    _, tasks = design
    task = _task(tasks, "department_report", "restored")
    env = Environment(task, "fixture")
    history = []
    while not env.frame.observation.review_open:
        _step(env, history, "get_task_status")
    artifact = env.frame.observation.artifact
    rows = [row.model_dump(mode="json") for row in task.data.expected.phases[-1].rows]
    _step(env, history, "write_artifact", artifact=artifact, rows=rows[:1])
    partial = render("structured_progress", env.frame, history).progress
    assert partial.accepted_current_draft and not partial.complete_current_draft
    assert len(partial.uncovered_work_items) == len(rows) - 1
    invalid = [{**rows[0], "value": rows[0]["value"] + 1}]
    assert _step(env, history, "write_artifact", artifact=artifact, rows=invalid).result.code == (
        "INVALID_ARGUMENT"
    )
    assert render("structured_progress", env.frame, history).progress == partial
    _step(env, history, "write_artifact", artifact=artifact, rows=rows)
    complete = render("structured_progress", env.frame, history).progress
    assert complete.complete_current_draft and not complete.uncovered_work_items


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        "{}",
        '{"action":{},"action":{}}',
        '{"action":{"operation":"stop"}}',
        '{"action":{"actor":"a","purpose":"x","operation":"stop"},"extra":true}',
    ],
)
def test_strict_single_action_output_rejects_malformed_replies(raw):
    assert decode_action(raw) == "null"


def test_input_admission_and_unresolved_reservation_guard(design):
    plan, tasks = design
    env = Environment(_task(tasks, "field_minimisation", "restricted"), "fixture")
    prior = Turn(frame=public_frame(env.frame, []), raw_action="x" * plan.settings.max_body_bytes)
    with pytest.raises(InputLimit):
        encode_request(plan.route, plan.settings, render("history", env.frame, [prior]))
    reservation = plan.budget.historical_reserve_per_request_usd_micros
    assert not quote_fits(plan.budget.approved_usd_micros, 0, 0, reservation)
    assert quote_fits(reservation * 2, reservation, 0, reservation)
    assert not quote_fits(reservation * 2, reservation, 1, reservation)


def test_full_offline_matrix_replay_and_missingness(design, tmp_path):
    plan, tasks = design
    full = tmp_path / "full"
    summary = execute(plan, tasks, full)
    assert verify(plan, tasks, full) == summary
    assert summary.assigned == summary.score_valid == 36
    assert summary.paid_requests == summary.actual_spend_usd_micros == 0
    assert summary.by_arm["minimal"].terminal_counts == {"action_budget_exhausted": 12}
    assert summary.by_arm["history"].full_reward == 12
    assert summary.by_arm["structured_progress"].full_reward == 12
    assert all(contrast.complete_worlds == 4 for contrast in summary.contrasts)
    failed = tmp_path / "failed"
    failure = execute(plan, tasks, failed, fail_at=70)
    assert verify(plan, tasks, failed) == failure
    assert failure.rendered_requests == 70 and failure.unanswered_fixture_requests == 1
    assert failure.hypothetical_unresolved_usd_micros == 309068
    assert all(
        item.complete_worlds == 0 and item.reward_difference is None for item in failure.contrasts
    )


def test_self_consistent_tampered_request_fails_independent_replay(design, tmp_path):
    plan, tasks = design
    path = tmp_path / "fault"
    execute(plan, tasks, path, fail_at=1)
    file = next((path / "assignments").glob("*.json"))
    evidence = json.loads(file.read_bytes())
    evidence["turns"][0]["request_sha256"] = "0" * 64
    updated = _json_line(evidence)
    file.write_bytes(updated)
    manifest = path / "run.json"
    run = json.loads(manifest.read_bytes())
    run["files"] = [
        item.model_dump(mode="json")
        for item in receipts({file.relative_to(path).as_posix(): updated})
    ]
    manifest.write_bytes(_json_line(run))
    with pytest.raises(PackError, match="independently replayed public turn"):
        verify(plan, tasks, path)
