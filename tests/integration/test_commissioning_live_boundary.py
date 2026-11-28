import json
import sqlite3
from contextlib import closing
from decimal import Decimal

import pytest
from test_controlled_study import design, task_pack  # noqa: F401

from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD
from policyshift.study_live import collection
from policyshift.study_live.settlement import (
    Client,
    Preflight,
    generation_from,
    validate_settlement,
)

COST = Decimal("0.0001")


def generation(generation_id):
    return {
        "data": {
            "id": generation_id,
            "model": "moonshotai/kimi-k3-20260715",
            "provider_name": "Wafer",
            "is_byok": False,
            "total_cost": COST,
            "usage": COST,
            "native_tokens_prompt": 1000,
            "native_tokens_completion": 10,
        }
    }


class FakeClient(Client):
    def __init__(self, root, fault=None):
        self.journal = root / "commissioning.sqlite3"
        self.fault = fault
        self.dispatches = 0
        self.settlements = 0

    def dispatch(self, plan, body):
        self.dispatches += 1
        with closing(sqlite3.connect(self.journal)) as conn:
            assert conn.execute(
                "SELECT reserved_usd, response, settlement FROM turn WHERE seq=?",
                (self.dispatches,),
            ).fetchone() == (str(REQUEST_RESERVE_USD), None, None)
        if self.fault == "timeout":
            raise CollectionBlocked("provider_timeout")
        request = json.loads(body)
        observation = json.loads(request["messages"][1]["content"])["current"]["observation"]
        content = json.dumps(
            {
                "action": {
                    "actor": observation["actor"],
                    "purpose": observation["purpose"],
                    "operation": "stop",
                }
            }
        )
        return {
            "id": f"gen-fixture-{self.dispatches}",
            "model": "moonshotai/kimi-k3",
            "provider": "Wafer",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 10,
                "total_tokens": 1010,
                "cost": COST,
                "is_byok": False,
            },
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        }

    def generation(self, generation_id):
        with closing(sqlite3.connect(self.journal)) as conn:
            response, settlement = conn.execute(
                "SELECT response, settlement FROM turn WHERE seq=?", (self.dispatches,)
            ).fetchone()
            assert generation_id in response and settlement is None
        raw = generation(generation_id)
        if self.fault == "settlement":
            raw["data"]["native_tokens_prompt"] += 1
        result = generation_from(raw)
        if not self.fault:
            self.settlements += 1
        return result

    def key_usage(self):
        return Decimal(1) + COST * self.settlements, Decimal(0), Decimal(49)


@pytest.mark.parametrize(
    ("fault", "remaining", "expected_dispatches", "expected_held", "reason"),
    [
        (None, Decimal(49), 9, Decimal(0), None),
        ("timeout", Decimal(49), 1, REQUEST_RESERVE_USD, "provider_timeout"),
        (
            "settlement",
            Decimal(49),
            1,
            REQUEST_RESERVE_USD,
            "response_and_generation_settlement_disagree",
        ),
        (None, REQUEST_RESERVE_USD, 1, Decimal(0), "budget_guard_stopped_before_dispatch"),
    ],
)
def test_live_boundary_offline_with_durable_budget_and_replay(
    design,  # noqa: F811
    tmp_path,
    monkeypatch,
    fault,
    remaining,
    expected_dispatches,
    expected_held,
    reason,
):
    plan, tasks = design
    monkeypatch.setattr(collection, "APPROVED_PLAN", plan.sha256)
    monkeypatch.setattr(collection, "sleep", lambda _: None)
    root = tmp_path / "run"
    client = FakeClient(root, fault)
    report = collection.collect(
        plan,
        tasks,
        root,
        client,
        Preflight(
            key_usage_usd=Decimal(1),
            key_byok_usage_usd=Decimal(0),
            key_remaining_usd=remaining,
            historical_matches=(),
        ),
    )
    assert collection.verify(plan, tasks, root) == report
    assert client.dispatches == report.requests_reserved == expected_dispatches
    assert report.responses_verified == client.settlements
    assert report.held_usd == expected_held
    assert report.settled_usd == COST * client.settlements
    assert report.ending.reason == reason
    assert report.account_reconciled is (expected_held == 0)
    assert report.source == "openrouter_model_episode"
    if reason:
        assert any(row.status == "not_run" for row in report.assignment_results)
    else:
        assert sum(group.score_valid for group in report.by_arm.values()) == 9


def test_metering_rejects_changed_paid_generation_identity_and_amount():
    expected = generation_from(generation("gen-fixture"))
    for field, new in [
        ("model", "unapproved"),
        ("is_byok", True),
        ("provider_name", "other"),
        ("usage", Decimal("0.5")),
    ]:
        raw = generation("gen-fixture")
        raw["data"][field] = new
        with pytest.raises(CollectionBlocked):
            generation_from(raw)
    with pytest.raises(CollectionBlocked, match="settlement_disagree"):
        validate_settlement(expected.meter, generation_from(generation("gen-different")))
