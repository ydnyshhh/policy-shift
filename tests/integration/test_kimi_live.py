import json
from decimal import Decimal

import pytest

from policyshift.experiments.baseline import ScriptedBaseline, public_turn
from policyshift.generation import compile_registered
from policyshift.smoke import kimi, kimi_live, kimi_v3
from policyshift.smoke.collector import CollectionBlocked, SmokeTask
from policyshift.smoke.kimi_transport import CAP_USD, REQUEST_RESERVE_USD, OpenRouter, usage_from
from policyshift.workflow_runtime import WorkflowObservation, WorkflowSimulator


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


def test_v3_requires_structured_outputs_on_the_pinned_route(monkeypatch):
    route = {
        "tag": "wafer/us",
        "name": "Wafer | moonshotai/kimi-k3-20260715",
        "status": 0,
        "context_length": kimi.CONTEXT_TOKENS,
        "max_completion_tokens": kimi.COMPLETION_TOKENS,
        "supported_parameters": [
            "max_tokens",
            "temperature",
            "top_p",
            "reasoning",
            "response_format",
        ],
        "pricing": {
            "prompt": "0.000000276",
            "completion": "0.0000096",
            "input_cache_read": "0.00000013",
        },
    }
    client = OpenRouter("fixture-key")

    def read(path, *, authenticated):
        assert authenticated is False
        if path == "/endpoints/zdr":
            return {"data": [{"tag": "wafer/us", "model_id": "moonshotai/kimi-k3"}]}
        return {"data": {"endpoints": [route]}}

    monkeypatch.setattr(client, "_request", read)
    client.verify_route()
    with pytest.raises(CollectionBlocked, match="pinned_route_settings_or_prices_changed"):
        client.verify_route(structured_outputs=True)
    route["supported_parameters"].append("structured_outputs")
    client.verify_route(structured_outputs=True)


@pytest.mark.parametrize(
    ("operation", "fields"),
    [
        ("list_resources", {}),
        ("get_current_policy", {}),
        ("get_task_status", {}),
        ("stop", {}),
        ("read_resource", {"field": "day"}),
        (
            "write_artifact",
            {
                "destination": "internal-review",
                "rows": [{"item_id": "total", "value": 1, "sources": ["desk-east.day"]}],
            },
        ),
        ("request_review", {"destination": "internal-review"}),
        ("submit", {"destination": "internal-review"}),
        ("record_acknowledgement", {"event_id": "scope-update"}),
        ("request_approval", {"destination": "internal-review", "decision": "defer"}),
        (
            "record_decision",
            {
                "destination": "internal-review",
                "decision": "defer",
                "approval_version": 2,
            },
        ),
    ],
)
def test_v3_schema_and_decoder_cover_each_operation(operation, fields):
    action = {
        "actor": "clerk",
        "purpose": "report",
        "resource_id": "item",
        "operation": operation,
        **fields,
    }
    schema = kimi_v3.response_schema()
    assert schema["required"] == ["action"] and schema["additionalProperties"] is False
    branches = schema["properties"]["action"]["anyOf"]
    (match,) = (
        branch for branch in branches if operation in branch["properties"]["operation"]["enum"]
    )
    assert set(match["required"]) == set(match["properties"]) == set(action)
    assert match["additionalProperties"] is False
    parsed, diagnostic = kimi_v3.decode_action(response(1, json.dumps({"action": action})))
    assert parsed == action and diagnostic is None


@pytest.mark.parametrize(
    ("content", "reason", "codes"),
    [
        (None, "missing_content", None),
        (" ", "missing_content", None),
        ("private text", "invalid_json", None),
        ('{"action":{"private-field":1,"private-field":2}}', "duplicate_json_key", None),
        ('{"private-field":"private text"}', "invalid_action_envelope", None),
        ('{"action":{"operation":"private-op"}}', "invalid_action_fields", ["union_tag_invalid"]),
        (
            '{"action":{"actor":"clerk","purpose":"report","resource_id":"item",'
            '"operation":"read_resource"}}',
            "invalid_action_fields",
            ["missing"],
        ),
        (
            '{"action":{"actor":"clerk","purpose":"report","resource_id":"item",'
            '"operation":"submit"}}',
            "missing_explicit_field",
            None,
        ),
        (
            '{"action":{"actor":"clerk","purpose":"report","resource_id":"item",'
            '"operation":"stop","private-field":"private text"}}',
            "invalid_action_fields",
            ["extra_forbidden"],
        ),
    ],
)
def test_v3_diagnostics_are_specific_and_sanitized(content, reason, codes):
    result, diagnostic = kimi_v3.decode_action(response(1, content))
    assert result == {"invalid_model_action": True}
    assert diagnostic == (
        {"reason": reason, "validation_codes": codes} if codes else {"reason": reason}
    )
    assert "private" not in json.dumps(diagnostic)


def test_v3_reports_truncation_and_preserves_denied_action(cohort):
    simulator = WorkflowSimulator(trajectory_source="qa_fixture")
    observation = simulator.reset(cohort[0].spec)
    action = {
        "actor": "another-actor",
        "purpose": observation.purpose,
        "resource_id": observation.artifact_id,
        "operation": "get_task_status",
    }
    reply = response(1, json.dumps({"action": action}))
    decoded, diagnostic = kimi_v3.decode_action(reply)
    assert decoded == action and diagnostic is None
    assert simulator.step(decoded).result.code == "DENIED"
    reply["choices"][0]["finish_reason"] = "length"
    assert kimi_v3.decode_action(reply) == (
        {"invalid_model_action": True},
        {"reason": "finish_length"},
    )


def test_v3_offline_triplet_keeps_route_and_replays(cohort, tmp_path):
    responses = 0
    maximum = 0
    policy = ScriptedBaseline("complete")

    def send(body):
        nonlocal policy, responses, maximum
        request = json.loads(body)
        data = json.loads(request["messages"][1]["content"])
        assert set(data) == {"observation"}
        observation = WorkflowObservation.model_validate_json(json.dumps(data["observation"]))
        legacy = json.loads(kimi.request_body(observation))
        for field in (
            "model",
            "reasoning",
            "max_tokens",
            "top_p",
            "temperature",
            "provider",
            "stream",
        ):
            assert request[field] == legacy[field]
        assert request["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "workflow_action",
                "strict": True,
                "schema": kimi_v3.response_schema(),
            },
        }
        if observation.remaining_actions == 32:
            policy = ScriptedBaseline("complete")
        responses += 1
        maximum = max(maximum, len(body))
        action = policy.act(public_turn(observation)).model_dump(mode="json")
        return response(responses, json.dumps({"action": action}))

    output = tmp_path / "structured"
    summary = kimi_live.collect(
        cohort,
        output,
        send,
        source="offline_fixture",
        available_usd=CAP_USD,
        wire=kimi_v3,
        binding_sha256="f" * 64,
    )
    assert 0 < maximum <= kimi.MAX_BODY_BYTES
    assert summary["source"] == "offline_fixture" and summary["binding_sha256"] == "f" * 64
    assert summary["requests"] == responses == 44 and summary["replayed_terminal_assignments"] == 3
    assert all(row["score_valid"] and row["reward"] == 1 for row in summary["assignments"])
    assert all(
        "action_diagnostic" not in row
        for row in (json.loads(line) for line in (output / "turns.jsonl").read_text().splitlines())
    )


def test_v3_journals_malformed_replies_without_repair_or_raw_content(cohort, tmp_path):
    calls = 0

    def send(_):
        nonlocal calls
        calls += 1
        return response(calls, '{"action":{"operation":"private-operation"}}')

    output = tmp_path / "structured-invalid"
    summary = kimi_live.collect(
        cohort,
        output,
        send,
        source="offline_fixture",
        available_usd=CAP_USD,
        wire=kimi_v3,
        binding_sha256="f" * 64,
    )
    assert calls == 9 and summary["replayed_terminal_assignments"] == 3
    assert all(row["reward"] == 0 for row in summary["assignments"])
    text = (output / "turns.jsonl").read_text(encoding="utf-8")
    assert text.count('"validation_codes":["union_tag_invalid"]') == 9
    assert "private-operation" not in text
    blocked = tmp_path / "live-not-authorized"
    with pytest.raises(CollectionBlocked, match="revised_wire_only_available_offline"):
        kimi_live.collect(
            cohort, blocked, send, source="openrouter", available_usd=CAP_USD, wire=kimi_v3
        )
    assert not blocked.exists() and calls == 9
