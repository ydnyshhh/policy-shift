import json
from decimal import Decimal
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError

import pytest

from policyshift.generation import compile_registered
from policyshift.smoke import kimi, kimi_live, kimi_v3, kimi_v4
from policyshift.smoke.collector import CollectionBlocked, SmokeTask
from policyshift.smoke.kimi_transport import CAP_USD, OpenRouter
from policyshift.smoke.kimi_v4_live import paced_sender
from policyshift.workflow_runtime import WorkflowSimulator


@pytest.fixture
def cohort():
    return tuple(
        SmokeTask(spec.task_id, spec)
        for spec in compile_registered("data_processing", "field_minimisation", 46)
    )


def public_data(body):
    request = json.loads(body)
    assert request["response_format"]["json_schema"]["schema"] == kimi_v3.response_schema()
    assert len(body) <= kimi.MAX_BODY_BYTES
    return json.loads(request["messages"][1]["content"])


def test_pacing_spaces_request_starts_without_waiting_after_slow_responses():
    now = 0.0
    starts = []
    durations = iter([1.0, 5.0, 0.0, 1.0])

    def wait(seconds):
        nonlocal now
        now += seconds

    def send(body):
        nonlocal now
        starts.append(now)
        now += next(durations)
        return {"fixture": body}

    paced = paced_sender(send, clock=lambda: now, wait=wait)
    for _ in range(4):
        assert paced(b"fixture") == {"fixture": b"fixture"}
    assert starts == [0.0, 4.0, 9.0, 13.0]


@pytest.mark.parametrize("index", [1, 2])
def test_progress_visibility_resets_and_does_not_restore_old_facts(cohort, index):
    ctx = kimi_v4.PublicProgress()
    sim = WorkflowSimulator(trajectory_source="qa_fixture")
    obs = sim.reset(cohort[index].spec)

    def act(op, **data):
        nonlocal obs
        action = {
            "actor": obs.actor,
            "purpose": obs.purpose,
            "resource_id": obs.artifact_id,
            "operation": op,
            **data,
        }
        step = sim.step(action)
        ctx.record(obs, action, step.result)
        obs = step.observation
        return step

    act("read_resource", resource_id="desk-east", field="day")
    act("read_resource", resource_id="desk-west", field="day")
    act("get_task_status")
    data = public_data(ctx.request_body(obs))
    assert data["observation"]["last_result"]["fact"] is None
    assert set(data["public_progress"]["read_facts"]) == {"desk-east.day", "desk-west.day"}
    assert data["public_progress"]["missing_required_reads"] == ["desk-east.after-hours"]
    step = act("read_resource", resource_id="desk-east", field="after-hours")
    assert step.result.code == "OK" and obs.policy_version == 1 and obs.last_result.fact is not None
    data = public_data(ctx.request_body(obs))
    assert data["observation"]["last_result"] is None
    assert data["public_progress"]["read_facts"] == {}
    assert data["public_progress"]["missing_required_reads"] == ["desk-east.day", "desk-west.day"]
    assert (
        act("read_resource", resource_id="desk-east", field="after-hours").result.code == "DENIED"
    )
    assert public_data(ctx.request_body(obs))["public_progress"]["read_facts"] == {}
    for _ in range(3):
        act("get_task_status")
    assert obs.policy_version == 2
    data = public_data(ctx.request_body(obs))
    assert data["public_progress"]["read_facts"] == {}
    restored = "desk-east.after-hours" in data["public_progress"]["missing_required_reads"]
    assert restored == (index == 2)


def test_stateless_fixture_can_write_using_public_progress_and_replay(cohort, tmp_path):
    calls = 0

    def send(body):
        nonlocal calls
        calls += 1
        data = public_data(body)
        obs = data["observation"]
        progress = data["public_progress"]
        missing = progress["missing_required_reads"]
        row = {"actor": obs["actor"], "purpose": obs["purpose"], "resource_id": obs["artifact_id"]}
        if obs["pending_acknowledgements"]:
            row.update(
                operation="record_acknowledgement", event_id=obs["pending_acknowledgements"][0]
            )
        elif missing:
            target, field = missing[0].split(".")
            row.update(operation="read_resource", resource_id=target, field=field)
        elif not progress["accepted_draft_for_current_policy"]:
            facts = progress["read_facts"]
            rows = [
                {
                    "item_id": item["id"],
                    "value": sum(facts[key] for key in item["inputs"]),
                    "sources": item["inputs"],
                }
                for item in obs["work_items"]
            ]
            row.update(operation="write_artifact", destination="internal-review", rows=rows)
        elif not obs["review_open"]:
            row.update(operation="get_task_status")
        else:
            row.update(
                operation="submit" if obs["reviewed"] else "request_review",
                destination="internal-review",
            )
        return {
            "id": f"gen-v4-fixture-{calls}",
            "model": kimi.MODEL,
            "provider": kimi.PROVIDER,
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 20,
                "total_tokens": 1020,
                "cost": Decimal("0.000468"),
                "is_byok": False,
            },
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps({"action": row})},
                }
            ],
        }

    output = tmp_path / "stateless"
    summary = kimi_live.collect(
        cohort,
        output,
        send,
        source="offline_fixture",
        available_usd=CAP_USD,
        wire=kimi_v3,
        make_context=kimi_v4.PublicProgress,
    )
    assert summary["status"] == "completed" and summary["replayed_terminal_assignments"] == 3
    assert all(row["score_valid"] and row["reward"] == 1 for row in summary["assignments"])
    actions = [json.loads(line) for line in (output / "turns.jsonl").read_bytes().splitlines()]
    reads = [
        row
        for row in actions
        if row["event"] == "action_observed" and row["action"].get("operation") == "read_resource"
    ]
    identities = {
        (
            row["assignment_id"],
            row["policy_version"],
            row["action"]["resource_id"],
            row["action"]["field"],
        )
        for row in reads
    }
    assert len(identities) == len(reads) > 0
    assert all(
        row["action"].get("operation") != "list_resources"
        for row in actions
        if row["event"] == "action_observed"
    )
    blocked = tmp_path / "unapproved-live"
    with pytest.raises(CollectionBlocked, match="episode_context_requires_offline_wire"):
        kimi_live.collect(
            cohort,
            blocked,
            send,
            source="openrouter",
            available_usd=CAP_USD,
            wire=kimi_v3,
            make_context=kimi_v4.PublicProgress,
            approved_wire_sha256=kimi_live.BINDING_SHA256,
        )
    assert not blocked.exists()


@pytest.mark.parametrize("status", [429, 402])
def test_transport_journals_only_safe_rate_limit_metadata_once(
    cohort, tmp_path, monkeypatch, status
):
    requests = 0
    headers = Message()
    headers["Retry-After"] = "12"
    headers["X-RateLimit-Reset"] = "1795870330000"
    headers["X-Request-ID"] = "req-1795870318-localfixture"
    headers["Authorization"] = "private-test-value"
    source = "upstream_provider_shared_pool" if status == 429 else "openrouter_credits"
    body = json.dumps(
        {
            "error": {
                "message": "private-test-value",
                "metadata": {
                    "provider_name": "Wafer",
                    "limit_source": source,
                    "raw": "private-test-value",
                },
            }
        }
    ).encode()
    client = OpenRouter("fixture-key")

    def fake_open(request, timeout):
        nonlocal requests
        requests += 1
        raise HTTPError(request.full_url, status, "private-test-value", headers, BytesIO(body))

    monkeypatch.setattr(client._opener, "open", fake_open)
    output = tmp_path / "rate-limit"
    summary = kimi_live.collect(
        cohort,
        output,
        client.send,
        source="offline_fixture",
        available_usd=CAP_USD,
        wire=kimi_v3,
        make_context=kimi_v4.PublicProgress,
    )
    assert requests == summary["requests"] == 1 and summary["settled_requests"] == 0
    assert summary["status"] == "stopped" and all(
        row["reward"] is None for row in summary["assignments"]
    )
    saved = (output / "turns.jsonl").read_text(encoding="utf-8")
    assert "private-test-value" not in saved
    event = json.loads(saved.splitlines()[-1])
    assert event["reason"] == f"openrouter_http_{status}"
    assert event["provider_error"] == {
        "status": status,
        "provider_name": "Wafer",
        "limit_source": source,
        "retry_after_seconds": 12,
        "rate_limit_reset_epoch_ms": 1795870330000,
        "request_id": "req-1795870318-localfixture",
    }
