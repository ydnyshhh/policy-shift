import json
from decimal import Decimal

import pytest

from policyshift.experiments.baseline import ScriptedBaseline, public_turn
from policyshift.generation import compile_registered
from policyshift.smoke import kimi_live
from policyshift.smoke.collector import CollectionBlocked, SmokeTask
from policyshift.smoke.kimi_transport import CAP_USD, REQUEST_RESERVE_USD, usage_from
from policyshift.workflow_runtime import WorkflowObservation


@pytest.fixture
def cohort():
    return tuple(
        SmokeTask(spec.task_id, spec)
        for spec in compile_registered("data_processing", "field_minimisation", 46)
    )


def response(n, content):
    return {
        "id": f"gen-fixture-{n}",
        "model": "moonshotai/kimi-k3",
        "provider": "Wafer",
        "usage": {
            "prompt_tokens": 1200,
            "completion_tokens": 10,
            "total_tokens": 1210,
            "cost": Decimal("0.0004272"),
            "is_byok": False,
            "completion_tokens_details": {"reasoning_tokens": 3},
        },
        "choices": [
            {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
        ],
    }


def test_scripted_triplet_replays_and_reconciles(cohort, tmp_path):
    responses = 0
    policy = ScriptedBaseline("complete")

    def send(body):
        nonlocal policy, responses
        request = json.loads(body)
        obs = json.loads(request["messages"][1]["content"])["observation"]
        observation = WorkflowObservation.model_validate_json(json.dumps(obs))
        if observation.remaining_actions == 32:
            policy = ScriptedBaseline("complete")
        responses += 1
        return response(responses, policy.act(public_turn(observation)).model_dump_json())

    output = tmp_path / "roundtrip"
    summary = kimi_live.collect(
        cohort, output, send, source="offline_fixture", available_usd=CAP_USD
    )
    assert summary["status"] == "completed"
    assert summary["requests"] == summary["settled_requests"] == responses == 44
    assert summary["replayed_terminal_assignments"] == 3
    assert Decimal(summary["observed_cost_usd"]) == responses * Decimal("0.0004272")
    journal = output / "turns.jsonl"
    entries = [json.loads(line) for line in journal.read_bytes().splitlines()]
    assert {entry["source"] for entry in entries} == {"offline_fixture"}
    assert all("choices" not in entry for entry in entries)
    action = next(row for row in entries if row["event"] == "action_observed")
    action["request_sha256"] = "0" * 64
    journal.write_text("\n".join(json.dumps(row) for row in entries), encoding="utf-8")
    with pytest.raises(CollectionBlocked, match="saved_action_replay_mismatch"):
        kimi_live.replay(cohort, journal)


@pytest.mark.parametrize(
    "bad_usage", [{"cost": "0.01"}, {"is_byok": True}, {"completion_tokens": 2049}]
)
def test_out_of_scope_usage_stops_on_first_request(cohort, tmp_path, bad_usage):
    reply = response(1, "{}")
    reply["usage"].update(bad_usage)
    summary = kimi_live.collect(
        cohort,
        tmp_path / "failed",
        lambda _: reply,
        source="offline_fixture",
        available_usd=CAP_USD,
    )
    assert summary["status"] == "stopped"
    assert summary["requests"] == 1 and summary["settled_requests"] == 0
    assert Decimal(summary["unsettled_reservation_usd"]) == REQUEST_RESERVE_USD
    assert summary["assignments"][0]["reward"] is None


def test_budget_reserves_full_next_request_before_transport(cohort, tmp_path):
    def send(_):
        raise AssertionError("The budget must block the request")

    summary = kimi_live.collect(
        cohort,
        tmp_path / "budget",
        send,
        source="offline_fixture",
        available_usd=REQUEST_RESERVE_USD - Decimal("0.000001"),
    )
    assert summary["requests"] == 0
    assert summary["failure"] == "budget_or_request_limit_reached"


def test_missing_cost_cannot_be_treated_as_zero():
    reply = response(1, "{}")
    del reply["usage"]["cost"]
    with pytest.raises(CollectionBlocked, match="missing_price_or_charge"):
        usage_from(reply)
