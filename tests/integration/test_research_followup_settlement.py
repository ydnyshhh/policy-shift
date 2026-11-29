import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from test_research_followup import historical, pack  # noqa: F401
from test_research_followup_cancelled import (
    AfterCancellation,
    _respond,
    cancelled_inputs,  # noqa: F401
)
from test_research_followup_live import COST, invoice, launch_inputs  # noqa: F401
from test_research_followup_recovery import stopped  # noqa: F401
from test_research_followup_resume import LinkedFake, linked_inputs  # noqa: F401

from policyshift.dataset import PackError, _json_line
from policyshift.procedural.spec import digest
from policyshift.research import followup_cancelled as cancelled
from policyshift.research import followup_live as live
from policyshift.research import followup_settlement as settlement
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD
from policyshift.study_live.settlement import SettlementPending


class LateReceipt(AfterCancellation):
    def complete(self, body):
        response = super().complete(body)
        if self.dispatches > 10:
            return _respond(response, body, "get_task_status")
        return response

    def generation(self, generation_id):
        if generation_id == "gen-fixture-13":
            raise SettlementPending(generation_id, 8, {"status": 404})
        return super().generation(generation_id)


class Continued(LinkedFake):
    def __init__(self, target, clock, *, fault=None, headroom=Decimal(20)):
        controls = tuple(invoice(f"gen-fixture-{seq}") for seq in (13, 12, 11))
        super().__init__(target, controls, clock, fault=fault, headroom=headroom)
        self.dispatches = 13

    def key_usage(self):
        usage, byok, headroom = super().key_usage()
        return usage + Decimal(1) + COST * 4, byok, headroom

    def complete(self, body):
        return _respond(super().complete(body), body, "stop")


@pytest.fixture
def late_stop(cancelled_inputs, monkeypatch):  # noqa: F811
    plan, tasks, previous, candidate, p, clock, _ = cancelled_inputs
    source = previous.parent / "late-stop"
    client = LateReceipt(
        source, (invoice("gen-fixture-8"), invoice("gen-fixture-7"), candidate), clock
    )
    monkeypatch.setattr(cancelled, "APPROVED", digest(_json_line(p.model_dump(mode="json"))))
    monkeypatch.setattr(settlement, "STOPPED_REQUEST", 13)
    monkeypatch.setattr(settlement, "SETTLED_ACTIONS", 3)
    monkeypatch.setattr(settlement, "sleep", lambda _: None)
    with closing(sqlite3.connect(previous / live.JOURNAL)) as conn:
        link = cancelled.link_preflight(client, p, conn)
        report = cancelled.collect_linked(plan, tasks, conn, p, link, source, client)
    assert report.ending.reason == "generation_settlement_unavailable"
    assert report.usage.reserved == 13 and report.usage.settled == 12
    receipt = invoice("gen-fixture-13")
    evidence = settlement.ReceiptEvidence(
        source="synthetic_qa_fixture",
        observed_utc=datetime(2026, 11, 29, tzinfo=UTC),
        request=13,
        journal_sha256=digest((source / live.JOURNAL).read_bytes()),
        summary_sha256=digest((source / "summary.json").read_bytes()),
        response_meter=receipt.meter,
        generation_status=200,
        generation_receipt=receipt,
        key_usage_usd=link.segment.preflight.key_usage_usd + 4 * COST,
        key_byok_usage_usd=Decimal(0),
        key_remaining_usd=Decimal(20),
        segment_key_delta_usd=4 * COST,
        confirmed_segment_receipts_usd=3 * COST,
        key_delta_minus_confirmed_segment_usd=COST,
    )
    evidence_file = source.parent / "evidence.json"
    evidence_file.write_bytes(_json_line(evidence.model_dump(mode="json")))
    return plan, tasks, p, source, evidence_file, clock


def test_link_preserves_the_late_response_and_finishes_in_order(late_stop, monkeypatch):
    plan, tasks, prior, source, evidence, clock = late_stop
    original = {p.name: p.read_bytes() for p in source.iterdir()}
    target = source.parent / "continued"
    client = Continued(target, clock)
    with settlement.recover(plan, tasks, prior, source, evidence) as (p, copy):
        assert (p.next_request, p.next_policy_action, p.settled_actions_replayed) == (14, 4, 3)
        assert p.active_cell == plan.assignments[7]
        assert p.prior_spend_usd == 13 * COST
        assert p.maximum_additional_spend_usd == 12 - 13 * COST
        monkeypatch.setattr(settlement, "APPROVED", digest(_json_line(p.model_dump(mode="json"))))
        selected = settlement.checked_segment(client, p, copy)
        assert "gen-fixture-13" in client.checked_metadata and not client.received
        report = settlement.collect_linked(plan, tasks, p, copy, selected, target, client)
        assert report == settlement.verify_link(plan, tasks, p, copy, target)
        assert report.usage.reserved == report.usage.settled == 18
        assert report.usage.cost_usd == COST * 18 and report.account_reconciled
        assert len(client.received) == 5 and digest(client.received[0]) == p.first_request_sha256
        assert report.results[7].assessment.metrics.decoded_actions == 4
        assert all(result.status == "score_valid" for result in report.results)
        assert report.review_status == "review_pending"
        with pytest.raises(FileExistsError):
            settlement.collect_linked(plan, tasks, p, copy, selected, target, client)
        with closing(sqlite3.connect(target / live.JOURNAL)) as db, db:
            db.execute("UPDATE turn SET settlement=NULL WHERE seq=13")
        with pytest.raises(PackError, match="prefix"):
            settlement.verify_link(plan, tasks, p, copy, target)
    assert {p.name: p.read_bytes() for p in source.iterdir()} == original


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("journal_sha256", "0" * 64, "does not bind"),
        ("request", 12, "does not identify"),
        ("key_delta_minus_confirmed_segment_usd", "0.001", "does not reconcile"),
    ],
)
def test_recovery_rejects_false_receipt_evidence(late_stop, field, value, reason):
    plan, tasks, prior, source, evidence, _ = late_stop
    bad = json.loads(evidence.read_bytes())
    bad[field] = value
    evidence.write_bytes(_json_line(bad))
    with (
        pytest.raises(PackError, match=reason),
        settlement.recover(plan, tasks, prior, source, evidence),
    ):
        pytest.fail("Invalid evidence reached the launch boundary")


def test_preflight_blocks_unapproved_digest_drift_and_insufficient_headroom(late_stop, monkeypatch):
    plan, tasks, prior, source, evidence, clock = late_stop
    target = source.parent / "unused"
    client = Continued(target, clock)
    with settlement.recover(plan, tasks, prior, source, evidence) as (p, copy):
        monkeypatch.setattr(settlement, "APPROVED", "0" * 64)
        with pytest.raises(CollectionBlocked, match="approval_pending"):
            settlement.checked_segment(client, p, copy)
        assert not client.checked_metadata
        monkeypatch.setattr(settlement, "APPROVED", digest(_json_line(p.model_dump(mode="json"))))
        receipt = client.controls["gen-fixture-13"]
        client.controls["gen-fixture-13"] = receipt.model_copy(
            update={"meter": receipt.meter.model_copy(update={"cost_usd": Decimal("0.02")})}
        )
        with pytest.raises(CollectionBlocked, match="response_and_generation_settlement_disagree"):
            settlement.checked_segment(client, p, copy)
        client.controls["gen-fixture-13"] = receipt
        client.fault = "key_drift"
        with pytest.raises(CollectionBlocked, match="saved_key_usage_changed"):
            settlement.checked_segment(client, p, copy)
        client.headroom = REQUEST_RESERVE_USD - Decimal("0.000001")
        with pytest.raises(CollectionBlocked, match="key_cannot_cover_first_reservation"):
            settlement.checked_segment(client, p, copy)
    assert not target.exists() and not client.received


@pytest.mark.parametrize(
    ("fault", "headroom", "reason", "held", "settled"),
    [
        ("hold", Decimal(20), "generation_settlement_unavailable", REQUEST_RESERVE_USD, 13),
        (None, REQUEST_RESERVE_USD, "budget_guard_stopped_before_dispatch", Decimal(0), 14),
    ],
)
def test_collection_stops_when_settlement_or_headroom_blocks_next_request(
    late_stop, monkeypatch, fault, headroom, reason, held, settled
):
    plan, tasks, prior, source, evidence, clock = late_stop
    target = source.parent / "new-hold"
    client = Continued(target, clock, fault=fault, headroom=headroom)
    with settlement.recover(plan, tasks, prior, source, evidence) as (p, copy):
        monkeypatch.setattr(settlement, "APPROVED", digest(_json_line(p.model_dump(mode="json"))))
        selected = settlement.checked_segment(client, p, copy)
        report = settlement.collect_linked(plan, tasks, p, copy, selected, target, client)
        assert report == settlement.verify_link(plan, tasks, p, copy, target)
        assert report.ending.reason == reason
        assert report.usage.reserved == 14 and report.usage.settled == settled
        assert report.usage.cost_usd == settled * COST and report.held_usd == held
        assert len(client.received) == 1 and digest(client.received[0]) == p.first_request_sha256
