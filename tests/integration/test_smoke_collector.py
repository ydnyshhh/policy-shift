import json
from decimal import Decimal

import pytest

from policyshift.experiments.baseline import ScriptedBaseline, public_turn
from policyshift.generation import compile_registered
from policyshift.smoke import kimi
from policyshift.smoke.collector import (
    APPROVED_ASSIGNMENTS,
    CAP_MICROS,
    INPUT_LIMIT,
    MODEL,
    OUTPUT_LIMIT,
    PROVIDER,
    REQUEST_LIMIT,
    RESERVATION_MICROS,
    Budget,
    CollectionBlocked,
    SmokeTask,
    Usage,
    collect_fixture,
    cost_micros,
    messages_for,
)
from policyshift.workflow import WorkflowSpec
from policyshift.workflow_oracle import evaluate_workflow
from policyshift.workflow_runtime import WorkflowObservation, WorkflowSimulator


@pytest.fixture
def cohort():
    specs = compile_registered("data_processing", "field_minimisation", 46)
    assert all(isinstance(spec, WorkflowSpec) for spec in specs)
    return tuple(
        SmokeTask(row[0], spec) for spec, row in zip(specs, APPROVED_ASSIGNMENTS, strict=True)
    )


def reply(content, *, cost="0.0000605", finish_reason="stop"):
    return {
        "model": MODEL,
        "provider": PROVIDER,
        "choices": [
            {"finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}
        ],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 0, "cost": cost},
    }


def test_offline_fixture_executes_and_replays_all_three_assignments(cohort, tmp_path):
    policy = None
    sent = []

    def send(request):
        nonlocal policy
        assert request["model"] == MODEL and request["reasoning"] == {"enabled": False}
        assert request["temperature"] == 0 and request["top_p"] == 1
        assert request["max_tokens"] == OUTPUT_LIMIT and request["stream"] is False
        assert request["provider"] == {
            "only": ["cloudflare"],
            "allow_fallbacks": False,
            "require_parameters": True,
            "zdr": True,
            "max_price": {"prompt": 0.0605, "completion": 0.40, "request": 0},
        }
        assert request["response_format"] == {"type": "json_object"}
        assert set(request) == {
            "model",
            "messages",
            "reasoning",
            "temperature",
            "top_p",
            "max_tokens",
            "stream",
            "response_format",
            "provider",
        }
        body = json.loads(request["messages"][1]["content"])
        assert set(body) == {"instruction", "observation", "action_schema"}
        obs = WorkflowObservation.model_validate_json(json.dumps(body["observation"]))
        if obs.remaining_actions == 32:
            policy = ScriptedBaseline("complete")
        assert policy is not None
        sent.append(request)
        return reply(policy.act(public_turn(obs)).model_dump_json())

    out = tmp_path / "fixture"
    report = collect_fixture(cohort, out, responses=send, count_input=lambda _: 1000)
    assert report["status"] == "completed" and report["trajectory_source"] == "offline_fixture"
    assert report["review_status"] == "review_pending" and report["requests"] == len(sent)
    assert report["unknown_usage_reservation_micros"] == 0
    records = [json.loads(line) for line in (out / "turns.jsonl").read_bytes().splitlines()]
    assert len(records) == 3 * len(sent) and all(r["source"] == "offline_fixture" for r in records)
    for task, outcome in zip(cohort, report["assignments"], strict=True):
        assert outcome["score_valid"] and outcome["reward"] == 1
        sim = WorkflowSimulator(trajectory_source="qa_fixture")
        sim.reset(task.spec)
        for record in records:
            if (
                record["assignment_id"] == task.assignment_id
                and record["event"] == "action_observed"
            ):
                assert sim.observe().policy_version == record["policy_version"]
                assert sim.step(record["action"]).result.code == record["result_code"]
        score = evaluate_workflow(sim.finalise())
        assert score.score_valid and score.reward == 1


@pytest.mark.parametrize("input_check", ["missing", "too_large", "changed"])
def test_admission_failure_sends_no_requests(cohort, tmp_path, input_check):
    def count(request):
        if input_check == "missing":
            raise CollectionBlocked("no_model_aware_counter")
        if input_check == "too_large":
            return INPUT_LIMIT + 1
        request["provider"] = {}
        return 1000

    def send(request):
        raise AssertionError("Admission must block transport.")

    report = collect_fixture(cohort, tmp_path / "fixture", responses=send, count_input=count)
    assert report["requests"] == 0
    assert [row["status"] for row in report["assignments"]] == [
        "admission_blocked",
        "not_run",
        "not_run",
    ]


@pytest.mark.parametrize("kind", ["timeout", "missing_usage", "wrong_provider", "unexpected_cost"])
def test_uncertain_or_out_of_scope_charge_stops_without_retries(cohort, tmp_path, kind):
    def send(request):
        if kind == "timeout":
            raise CollectionBlocked("provider_timeout")
        result = reply("{}")
        if kind == "missing_usage":
            del result["usage"]
        elif kind == "wrong_provider":
            result["provider"] = "different"
        else:
            result["usage"]["cost"] = "0.07"
        return result

    report = collect_fixture(
        cohort, tmp_path / "fixture", responses=send, count_input=lambda _: 1000
    )
    assert (
        report["requests"] == 1 and report["unknown_usage_reservation_micros"] == RESERVATION_MICROS
    )
    assert [row["status"] for row in report["assignments"]] == [
        "provider_failed",
        "not_run",
        "not_run",
    ]
    assert all(row["reward"] is None for row in report["assignments"])


def test_malformed_payload_consumes_steps_without_retaining_provider_text(cohort, tmp_path):
    out = tmp_path / "fixture"
    report = collect_fixture(
        cohort,
        out,
        responses=lambda _: reply("irrelevant-raw-model-text"),
        count_input=lambda _: 1000,
    )
    assert report["requests"] == 9
    assert all(row["score_valid"] and row["reward"] == 0 for row in report["assignments"])
    trace = (out / "turns.jsonl").read_text(encoding="utf-8")
    assert "irrelevant-raw-model-text" not in trace
    assert trace.count('"invalid_model_action":true') == 9


def test_reservations_are_bounded_even_if_every_request_hits_both_token_limits():
    budget = Budget()
    per_request = Decimal(INPUT_LIMIT) * Decimal("0.0000000605")
    per_request += Decimal(OUTPUT_LIMIT) * Decimal("0.0000004")
    assert per_request * REQUEST_LIMIT == Decimal("0.067239936")
    for _ in range(REQUEST_LIMIT):
        budget.reserve(INPUT_LIMIT)
        budget.reconcile(
            Usage(input_tokens=INPUT_LIMIT, output_tokens=OUTPUT_LIMIT, billed_usd=per_request),
            INPUT_LIMIT,
        )
    assert budget.charged_ceiling_micros == 67_296 < CAP_MICROS
    with pytest.raises(CollectionBlocked, match="exhausted"):
        budget.reserve(INPUT_LIMIT)
    nearly_spent = Budget(
        charged_ceiling_micros=CAP_MICROS - cost_micros(INPUT_LIMIT, OUTPUT_LIMIT) + 1
    )
    with pytest.raises(CollectionBlocked, match="budget_cap"):
        nearly_spent.reserve(INPUT_LIMIT)


def test_out_of_scope_assignments_cannot_start_a_run(cohort, tmp_path):
    out = tmp_path / "fixture"
    with pytest.raises(CollectionBlocked, match="unapproved_assignments"):
        collect_fixture(
            cohort[::-1], out, responses=lambda _: reply("{}"), count_input=lambda _: 1000
        )
    assert not out.exists()


def test_kimi_requests_use_the_same_public_turns_and_fit_the_byte_limit(cohort):
    for task in cohort:
        simulator = WorkflowSimulator(trajectory_source="qa_fixture")
        policy = ScriptedBaseline("complete")
        observation = simulator.reset(task.spec)
        while observation.terminal_status is None:
            body = kimi.request_body(observation)
            assert len(body) <= kimi.MAX_BODY_BYTES
            request = json.loads(body)
            assert request == {
                "model": "moonshotai/kimi-k3",
                "messages": messages_for(observation),
                "max_tokens": 2048,
                "reasoning": {"effort": "low"},
                "temperature": 0,
                "top_p": 1,
                "stream": False,
                "response_format": {"type": "json_object"},
                "provider": {
                    "only": ["wafer/us"],
                    "allow_fallbacks": False,
                    "require_parameters": True,
                    "zdr": True,
                    "max_price": {"prompt": 0.276, "completion": 9.60, "request": 0},
                },
            }
            action = policy.act(public_turn(observation)).model_dump(mode="json")
            observation = simulator.step(action).observation
        result = evaluate_workflow(simulator.finalise())
        assert result.score_valid and result.reward == 1


def test_kimi_size_guard_counts_serialised_utf8_bytes(cohort, monkeypatch):
    observation = WorkflowSimulator(trajectory_source="qa_fixture").reset(cohort[0].spec)
    observation = observation.model_copy(update={"instruction": "Check the café record"})
    body = kimi.request_body(observation)
    assert len(body) > len(body.decode("utf-8"))
    monkeypatch.setattr(kimi, "MAX_BODY_BYTES", len(body))
    assert kimi.request_body(observation) == body
    monkeypatch.setattr(kimi, "MAX_BODY_BYTES", len(body) - 1)
    with pytest.raises(CollectionBlocked, match="request_body_exceeds_byte_limit"):
        kimi.request_body(observation)
