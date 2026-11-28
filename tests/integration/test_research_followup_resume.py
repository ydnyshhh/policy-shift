import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from test_research_followup import historical, pack  # noqa: F401
from test_research_followup_live import COST, FakeClient, invoice, launch_inputs  # noqa: F401
from test_research_followup_recovery import _evidence, stopped  # noqa: F401

from policyshift.core import canonical_json
from policyshift.dataset import PackError, _json_line
from policyshift.procedural.spec import digest
from policyshift.research import followup_live as live
from policyshift.research import followup_resume as resume
from policyshift.research.followup_attribution import ApprovalProposal, Window
from policyshift.research.followup_live import JOURNAL
from policyshift.research.followup_recovery import prepare
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD
from policyshift.study_live.settlement import SettlementPending


class LinkedFake(FakeClient):
    def __init__(self, target, controls, clock, *, headroom=Decimal(20), fault=None):
        super().__init__(target, controls, clock, headroom=headroom, fault=fault)
        self.dispatches = 2
        self.key_reads = 0
        self.received = []

    def complete(self, body):
        self.received.append(body)
        return super().complete(body)

    def generation(self, generation_id):
        if generation_id not in self.controls and self.fault == "hold":
            raise SettlementPending(generation_id, 8, {"status": 404})
        return super().generation(generation_id)

    def key_usage(self):
        self.key_reads += 1
        delta = Decimal("0.01") if self.fault == "key_drift" and self.key_reads > 1 else Decimal(0)
        return Decimal(3) + COST * self.settlements + delta, Decimal(0), self.headroom


@pytest.fixture
def linked_inputs(stopped, monkeypatch):  # noqa: F811
    plan, tasks, original, before = stopped
    receipt, audit = _evidence(original, before, Decimal("0.05"))
    prefix = prepare(plan, tasks, original, receipt, audit, original.parent / "prefix")
    window = Window(
        cutoff_utc=datetime(2026, 11, 28, 20, 15, 20, tzinfo=UTC),
        generation_count=1,
        unmatched_key_usage_usd=Decimal("0.05"),
        non_journal_generation_cost_usd=Decimal("0.05"),
        residual_usd=Decimal(0),
    )
    approval = ApprovalProposal(
        stopped_prefix=prefix,
        activity_csv_sha256="1" * 64,
        activity_receipts_sha256="2" * 64,
        original_gap=window,
        latest_audited_gap=window,
        non_journal_providers=("synthetic-fixture",),
        maximum_additional_spend_usd=prefix.remaining_cap_based_on_receipts_usd,
    )
    proposal = original.parent / "proposal.json"
    proposal.write_bytes(_json_line(approval.model_dump(mode="json")))
    monkeypatch.setattr(resume, "APPROVED_CONTINUATION", digest(proposal.read_bytes()))
    monkeypatch.setattr(resume, "sleep", lambda _: None)
    clock = [0.0]
    monkeypatch.setattr(live, "monotonic", lambda: clock[0])
    monkeypatch.setattr(live, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    controls = (invoice("gen-fixture-2"), invoice("gen-fixture-1"), invoice("gen-fixture-control"))
    monkeypatch.setattr(resume, "_controls", lambda _: controls)
    return plan, tasks, original, receipt, audit, proposal, controls, clock


def test_linked_launch_preserves_prefix_and_replays_all_assignments(linked_inputs):
    plan, tasks, original, receipt, audit, proposal, controls, clock = linked_inputs
    originals = {p.name: p.read_bytes() for p in original.iterdir()}
    target = original.parent / "linked"
    client = LinkedFake(target, controls, clock)
    with resume.recovered(plan, tasks, original, receipt, audit, proposal) as (approved, copy):
        segment = resume.checked_segment(client, approved, copy)
        assert not client.received
        assert not live._fits(Decimal("11.70"), resume._launch(copy), segment)
        result = resume.collect_linked(plan, tasks, copy, segment, target, client)
        assert result == resume.verify_link(plan, tasks, approved, copy, target)
        assert result.usage.settled == result.usage.reserved
        assert result.usage.cost_usd == COST * result.usage.settled
        assert result.account_delta_usd == result.usage.cost_usd and result.account_reconciled
        assert result.held_usd == 0
        assert all(r.status == "score_valid" for r in result.results)
        assert result.run_id == approved.stopped_prefix.preserved_run_id
        assert digest(client.received[0]) == approved.stopped_prefix.next_request.body_sha256
        assert len(client.received) == result.usage.reserved - 2
        with pytest.raises(FileExistsError):
            resume.collect_linked(plan, tasks, copy, segment, target, client)
        with closing(sqlite3.connect(target / JOURNAL)) as conn, conn:
            conn.execute("UPDATE turn SET request_bytes=request_bytes+1 WHERE seq=1")
        with pytest.raises(PackError, match="prefix"):
            resume.verify_link(plan, tasks, approved, copy, target)
    assert {p.name: p.read_bytes() for p in original.iterdir()} == originals


@pytest.mark.parametrize(
    ("fault", "headroom", "stop", "held"),
    [
        ("hold", Decimal(20), "generation_settlement_unavailable", REQUEST_RESERVE_USD),
        (None, REQUEST_RESERVE_USD, "budget_guard_stopped_before_dispatch", Decimal(0)),
    ],
)
def test_linked_hold_and_headroom_are_incremental(linked_inputs, fault, headroom, stop, held):
    plan, tasks, original, receipt, audit, proposal, controls, clock = linked_inputs
    target = original.parent / "linked"
    client = LinkedFake(target, controls, clock, fault=fault, headroom=headroom)
    with resume.recovered(plan, tasks, original, receipt, audit, proposal) as (approved, copy):
        segment = resume.checked_segment(client, approved, copy)
        result = resume.collect_linked(plan, tasks, copy, segment, target, client)
        assert result == resume.verify_link(plan, tasks, approved, copy, target)
        assert result.usage.reserved == 3 and len(client.received) == 1
        assert result.ending.reason == stop and result.held_usd == held
        assert result.usage.settled == (2 if held else 3)


def test_linked_rejects_changed_approval_and_key_drift(linked_inputs):
    plan, tasks, original, receipt, audit, proposal, controls, clock = linked_inputs
    target = original.parent / "linked"
    client = LinkedFake(target, controls, clock, fault="key_drift")
    with resume.recovered(plan, tasks, original, receipt, audit, proposal) as (approved, copy):
        with pytest.raises(CollectionBlocked, match="saved_key_usage_changed"):
            resume.checked_segment(client, approved, copy)
    tampered = json.loads(proposal.read_bytes())
    tampered["maximum_additional_spend_usd"] = "12"
    proposal.write_bytes(canonical_json(tampered))
    with pytest.raises(CollectionBlocked, match="outside_approval"):
        with resume.recovered(plan, tasks, original, receipt, audit, proposal):
            pytest.fail("Unapproved continuation passed")
    assert not target.exists() and client.received == []
