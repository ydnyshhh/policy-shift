import json
import sqlite3
from contextlib import closing
from decimal import Decimal

import pytest
from test_controlled_study import design, task_pack  # noqa: F401

from policyshift.dataset import PackError, _json_line
from policyshift.procedural.spec import digest
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD, ProviderHTTPFailure
from policyshift.study_live import collection, settlement
from policyshift.study_live.continuation import resume
from policyshift.study_live.recovery import prepare
from policyshift.study_live.settlement import (
    Client,
    Preflight,
    SettlementPending,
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


@pytest.fixture
def metadata_clock(monkeypatch):
    clock = [0]
    monkeypatch.setattr(settlement, "monotonic", lambda: clock[0])

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(settlement, "sleep", sleep)
    return clock


def test_delayed_lookup_survives_original_polling_window(metadata_clock, monkeypatch):
    client = Client("test-fixture")
    starts = []

    def lookup(path, *, body=None):
        assert body is None and path == "/generation?id=gen-fixture"
        starts.append(metadata_clock[0])
        if len(starts) <= 5:
            raise ProviderHTTPFailure(404, {"status": 404})
        return generation("gen-fixture")

    monkeypatch.setattr(client, "_request", lookup)
    assert client.generation("gen-fixture") == generation_from(generation("gen-fixture"))
    assert starts == [0, 1, 3, 7, 15, 30]


def test_lookup_honours_retry_after_and_preserves_last_failure(metadata_clock, monkeypatch):
    client = Client("test-fixture")
    starts = []

    def lookup(path, *, body=None):
        assert body is None and path == "/generation?id=gen-fixture"
        starts.append(metadata_clock[0])
        raise ProviderHTTPFailure(429, {"status": 429, "retry_after_seconds": 60})

    monkeypatch.setattr(client, "_request", lookup)
    with pytest.raises(SettlementPending) as pending:
        client.generation("gen-fixture")
    assert starts == [0, 60]
    assert pending.value.evidence == {
        "status": 429,
        "retry_after_seconds": 60,
        "generation_id": "gen-fixture",
        "lookup_attempts": 2,
        "lookup_retry_window_seconds": 120,
    }


def test_permanent_lookup_failure_stops_immediately(metadata_clock, monkeypatch):
    client = Client("test-fixture")
    starts = []

    def lookup(path, *, body=None):
        assert body is None and path == "/generation?id=gen-fixture"
        starts.append(metadata_clock[0])
        raise ProviderHTTPFailure(401, {"status": 401})

    monkeypatch.setattr(client, "_request", lookup)
    with pytest.raises(ProviderHTTPFailure, match="openrouter_http_401"):
        client.generation("gen-fixture")
    assert starts == [0]


@pytest.mark.parametrize("terminal_response", [False, True])
def test_delayed_receipt_prepares_exact_next_turn_without_mutating_original(
    design,  # noqa: F811
    terminal_response,
    tmp_path,
    monkeypatch,
):
    plan, tasks = design
    monkeypatch.setattr(collection, "APPROVED_PLAN", plan.sha256)
    root = tmp_path / "original"

    class Delayed(FakeClient):
        def dispatch(self, plan, body):
            reply = super().dispatch(plan, body)
            if not terminal_response:
                message = reply["choices"][0]["message"]
                data = json.loads(message["content"])
                data["action"]["operation"] = "get_task_status"
                message["content"] = json.dumps(data)
            return reply

        def generation(self, generation_id):
            raise SettlementPending(generation_id, 8, {"status": 404})

    fake = Delayed(root)
    original = collection.collect(
        plan,
        tasks,
        root,
        fake,
        Preflight(
            key_usage_usd=Decimal(1),
            key_byok_usage_usd=Decimal(0),
            key_remaining_usd=Decimal(49),
            historical_matches=(),
        ),
    )
    assert original.held_usd == REQUEST_RESERVE_USD
    assert original.ending.provider_error["status"] == 404
    original_artifacts = {path.name: path.read_bytes() for path in root.iterdir()}
    proof = {
        "request": 1,
        "generation": "gen-fixture-1",
        "reported_cost_usd": str(COST),
        "generation_verification": generation_from(generation("gen-fixture-1")).model_dump(
            mode="json"
        ),
        "key_usage_usd": str(Decimal(1) + COST),
        "key_byok_usage_usd": "0",
        "key_remaining_usd": str(Decimal(49) - COST),
    }
    receipt = tmp_path / "receipt.json"
    receipt.write_bytes(_json_line(proof))
    output = tmp_path / "recovery"
    proposal = prepare(plan, tasks, root, receipt, output)
    continuation = prepare(plan, tasks, root, receipt, tmp_path / "independent")
    assert proposal == continuation and proposal.approval_status == "pending"
    assert proposal.next_request.ordinal == 2
    assert proposal.next_request.logical_action == (1 if terminal_response else 2)
    assert (
        proposal.next_request.assignment_id
        == plan.assignments[int(terminal_response)].assignment.id
    )
    assert proposal.maximum_additional_spend_usd == Decimal(12) - COST
    assert proposal.previous_verified_spend_usd == COST and proposal.prior_unresolved_usd == 0
    assert len(proposal.work) == (8 if terminal_response else 9)
    assert fake.dispatches == 1
    assert {path.name: path.read_bytes() for path in root.iterdir()} == original_artifacts
    assert collection.verify(plan, tasks, root) == original
    with pytest.raises(PackError, match="outside the original run"):
        prepare(plan, tasks, root, receipt, root / "bad-output")

    proposed = output / "proposal.json"
    monkeypatch.setattr(collection, "APPROVED_CONTINUATION", digest(proposed.read_bytes()))
    monkeypatch.setattr(collection, "sleep", lambda _: None)
    destination = tmp_path / "linked"

    class Linked(FakeClient):
        def __init__(self):
            super().__init__(destination)
            self.dispatches = 1
            self.checked = []
            self.available = Decimal(0)

        def verify_route(self, *, structured_outputs=False):
            assert structured_outputs
            self.checked.append("route")

        def dispatch(self, plan, body):
            if self.dispatches == 1:
                assert self.checked == ["route", "generation", "balance"]
                assert digest(body) == proposal.next_request.sha256
            return super().dispatch(plan, body)

        def generation(self, generation_id):
            if generation_id == "gen-fixture-1":
                self.checked.append("generation")
                return generation_from(generation(generation_id))
            return super().generation(generation_id)

        def key_usage(self):
            self.checked.append("balance")
            return Decimal(5) + COST * self.settlements, Decimal(0), self.available

    linked = Linked()
    with pytest.raises(CollectionBlocked, match="budget_guard"):
        resume(plan, tasks, root, receipt, proposed, destination, linked)
    assert linked.dispatches == 1 and not destination.exists()
    linked.available = Decimal(45)
    linked.checked.clear()
    report = resume(plan, tasks, root, receipt, proposed, destination, linked)
    assert report == collection.verify(plan, tasks, destination)
    assert report.requests_reserved == 9 + int(not terminal_response)
    assert report.settled_usd == report.account_delta_usd == COST * report.requests_reserved
    assert report.account_reconciled and not report.held_usd
    assert sum(group.score_valid for group in report.by_arm.values()) == 9
    assert linked.dispatches == report.requests_reserved
    assert {path.name: path.read_bytes() for path in root.iterdir()} == original_artifacts
    with pytest.raises(PackError, match="new continuation directory"):
        resume(plan, tasks, root, receipt, proposed, destination, linked)
    assert linked.dispatches == report.requests_reserved

    receipt.write_bytes(_json_line({**proof, "key_usage_usd": "1"}))
    with pytest.raises(PackError, match="verified charges"):
        prepare(plan, tasks, root, receipt, tmp_path / "unbalanced")
    assert not (tmp_path / "unbalanced").exists()
