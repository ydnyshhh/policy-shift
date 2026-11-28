import json
import sqlite3
from contextlib import closing
from decimal import Decimal

import pytest
from test_research_followup import historical, pack  # noqa: F401

from policyshift.core import sha256_json
from policyshift.dataset import PackError
from policyshift.research import followup_live as live
from policyshift.research.followup import build
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD, cost_ceiling
from policyshift.study.harness import Input, synthetic_reply
from policyshift.study_live.settlement import Generation, Meter, SettlementPending

COST = Decimal("0.0001")


def invoice(generation):
    return Generation(
        meter=Meter(generation=generation, prompt=1000, completion=10, cost_usd=COST),
        model="moonshotai/kimi-k3-20260715",
        provider="Wafer",
        is_byok=False,
    )


class FakeClient(live.FollowupClient):
    def __init__(self, root, controls, clock, *, fault=None, headroom=Decimal(24)):
        self.journal = root / live.JOURNAL
        self.controls = {g.meter.generation: g for g in controls}
        self.clock = clock
        self.fault = fault
        self.headroom = headroom
        self.dispatches = 0
        self.settlements = 0
        self.checked_metadata = []
        self.last_start = None
        self.schemas = []

    def verify_route(self, *, structured_outputs=False):
        assert structured_outputs
        self.checked_metadata.append("route")
        if self.fault == "drift":
            raise CollectionBlocked("route_drift")

    def complete(self, body):
        if self.last_start is not None:
            assert self.clock[0] - self.last_start >= 4
        self.last_start = self.clock[0]
        self.dispatches += 1
        with closing(sqlite3.connect(self.journal)) as conn:
            assert conn.execute(
                "SELECT reserved_usd, response, settlement FROM turn WHERE seq=?",
                (self.dispatches,),
            ).fetchone() == (str(REQUEST_RESERVE_USD), None, None)
        if self.fault == "timeout":
            raise CollectionBlocked("provider_timeout")
        request = json.loads(body)
        options = request["provider"]
        assert options["only"] == ["wafer/us"] and options["zdr"] and not options["allow_fallbacks"]
        self.schemas.append(sha256_json(request["response_format"]["json_schema"]["schema"]))
        visible = Input.model_validate_json(request["messages"][1]["content"])
        reply = synthetic_reply(visible)
        if self.fault == "malformed" and self.dispatches <= 3:
            reply = '{"action":false}'
        return {
            "id": "gen-historical-1"
            if self.fault == "duplicate"
            else f"gen-fixture-{self.dispatches}",
            "model": "moonshotai/kimi-k3",
            "provider": "Wafer",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 10,
                "total_tokens": 1010,
                "cost": COST,
                "is_byok": False,
            },
            "choices": [{"finish_reason": "stop", "message": {"content": reply}}],
        }

    def generation(self, generation_id):
        if generation_id in self.controls:
            self.checked_metadata.append(generation_id)
            return self.controls[generation_id]
        with closing(sqlite3.connect(self.journal)) as conn:
            response, receipt = conn.execute(
                "SELECT response, settlement FROM turn WHERE seq=?", (self.dispatches,)
            ).fetchone()
            assert generation_id in response and receipt is None
        if self.fault == "pending":
            raise SettlementPending(generation_id, 3, {"status": 404})
        result = invoice(generation_id)
        if self.fault == "mismatch":
            return result.model_copy(
                update={"meter": result.meter.model_copy(update={"prompt": 999})}
            )
        self.settlements += 1
        return result

    def key_usage(self):
        self.checked_metadata.append("key")
        return Decimal(1) + COST * self.settlements, Decimal(0), self.headroom


@pytest.fixture
def launch_inputs(historical, tmp_path, monkeypatch):  # noqa: F811
    parent, tasks = historical
    plan = build(parent, tasks)
    root = tmp_path / "run"
    clock = [0.0]
    monkeypatch.setattr(live, "APPROVED_PLAN", plan.sha256)
    monkeypatch.setattr(live, "monotonic", lambda: clock[0])
    monkeypatch.setattr(live, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    controls = tuple(invoice(f"gen-historical-{n}") for n in (1, 2, 3))
    return plan, tasks, root, controls, clock


def test_fixture_runs_all_12_assignments_and_replays(launch_inputs):
    plan, tasks, root, controls, clock = launch_inputs
    client = FakeClient(root, controls, clock)
    checked = live.preflight(client, controls)
    assert client.checked_metadata == ["route", *client.controls, "key"]
    assert client.dispatches == 0
    report = live.collect(plan, tasks, root, client, checked, source="synthetic_qa_fixture")
    assert report == live.verify(plan, tasks, root)
    assert report.source == "synthetic_qa_fixture"
    assert [r.cell for r in report.results] == list(plan.assignments)
    assert set(client.schemas) == set(plan.interfaces.values())
    assert report.account_reconciled and report.held_usd == 0
    assert report.usage.reserved == report.usage.settled == 308
    assert report.usage.cost_usd == 308 * COST
    assert report.primary_mean_difference == 0
    assert all(
        group.full_strict_reward == group.score_valid == 6 for group in report.by_interface.values()
    )
    with pytest.raises(FileExistsError):
        live.collect(plan, tasks, root, client, checked, source="synthetic_qa_fixture")
    assert client.dispatches == 308
    with closing(sqlite3.connect(root / live.JOURNAL)) as conn, conn:
        conn.execute("UPDATE turn SET request_sha256='changed' WHERE seq=1")
    with pytest.raises(PackError, match="independent replay"):
        live.verify(plan, tasks, root)


@pytest.mark.parametrize(
    ("fault", "headroom", "stop", "held"),
    [
        ("timeout", Decimal(24), "provider_timeout", REQUEST_RESERVE_USD),
        ("pending", Decimal(24), "generation_settlement_unavailable", REQUEST_RESERVE_USD),
        (
            "mismatch",
            Decimal(24),
            "response_and_generation_settlement_disagree",
            REQUEST_RESERVE_USD,
        ),
        (
            "duplicate",
            Decimal(24),
            "response_route_usage_or_generation_unverified",
            REQUEST_RESERVE_USD,
        ),
        (None, REQUEST_RESERVE_USD, "budget_guard_stopped_before_dispatch", Decimal(0)),
    ],
)
def test_failure_keeps_evidence_stops_dispatch_and_suppresses_contrast(
    launch_inputs, fault, headroom, stop, held
):
    plan, tasks, root, controls, clock = launch_inputs
    client = FakeClient(root, controls, clock, fault=fault, headroom=headroom)
    checked = live.preflight(client, controls)
    report = live.collect(plan, tasks, root, client, checked, source="synthetic_qa_fixture")
    assert live.verify(plan, tasks, root) == report
    assert report.usage.reserved == client.dispatches == 1
    assert report.held_usd == held and report.ending.reason == stop
    assert report.primary_mean_difference is None
    assert report.results[0].status == "unfinished"
    assert all(r.status == "not_run" for r in report.results[1:])


def test_malformed_actions_are_charged_without_policy_classification(launch_inputs):
    plan, tasks, root, controls, clock = launch_inputs
    client = FakeClient(root, controls, clock, fault="malformed")
    report = live.collect(
        plan, tasks, root, client, live.preflight(client, controls), source="synthetic_qa_fixture"
    )
    first = report.results[0]
    assert first.assessment and first.usage.settled == 3 and first.valid_share == 0
    assert first.assessment.metrics.unclassifiable_actions == 3
    assert first.assessment.metrics.observed_authorization_compliance is None
    assert report.worlds[0].candidate_minus_baseline == pytest.approx(1 / 3)
    assert report.primary_mean_difference == pytest.approx(1 / 6)


def test_preflight_blocks_route_drift_low_key_headroom_and_changed_plan(launch_inputs):
    plan, tasks, root, controls, clock = launch_inputs
    for fault, headroom, reason in (
        ("drift", Decimal(24), "route_drift"),
        (None, Decimal(0), "key_cannot_cover_first_reservation"),
    ):
        client = FakeClient(root, controls, clock, fault=fault, headroom=headroom)
        with pytest.raises(CollectionBlocked, match=reason):
            live.preflight(client, controls)
        assert client.dispatches == 0 and not root.exists()
    client = FakeClient(root, controls, clock)
    with pytest.raises(CollectionBlocked, match="outside_approval"):
        live.collect(
            plan.model_copy(update={"max_requests": 769}),
            tasks,
            root,
            client,
            live.preflight(client, controls),
            source="synthetic_qa_fixture",
        )
    assert client.dispatches == 0


def test_twelve_dollars_is_hard_ceiling_with_larger_key_headroom(launch_inputs):
    plan, _, root, controls, clock = launch_inputs
    client = FakeClient(root, controls, clock, headroom=Decimal(100))
    launch = live.Launch(
        source="synthetic_qa_fixture",
        approval_source="synthetic_qa_fixture",
        plan_sha256=plan.sha256,
        historical_journal_sha256=live.HISTORICAL_JOURNAL,
        run_id="fixture",
        cap_usd=Decimal(12),
        preflight=live.preflight(client, controls),
    )
    assert live._fits(Decimal(12) - REQUEST_RESERVE_USD, launch)
    assert not live._fits(Decimal("11.70"), launch)
    assert cost_ceiling(1048576, 2048) == REQUEST_RESERVE_USD
