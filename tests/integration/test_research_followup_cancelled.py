import json
import sqlite3
from contextlib import closing
from decimal import Decimal

import pytest
from test_research_followup import historical, pack  # noqa: F401
from test_research_followup_live import COST, invoice, launch_inputs  # noqa: F401
from test_research_followup_recovery import stopped  # noqa: F401
from test_research_followup_resume import LinkedFake, linked_inputs  # noqa: F401

from policyshift.core import canonical_json
from policyshift.dataset import PackError, _json_line
from policyshift.procedural.spec import digest
from policyshift.research import followup_cancelled as cancelled
from policyshift.research import followup_live as live
from policyshift.research import followup_resume as resume
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD


def _respond(response, body, operation):
    view = json.loads(json.loads(body)["messages"][1]["content"])["current"]["observation"]
    response["choices"][0]["message"]["content"] = canonical_json(
        {"action": {"actor": view["actor"], "purpose": view["purpose"], "operation": operation}}
    ).decode()
    return response


class TimeoutDuringSeventhAssignment(LinkedFake):
    def complete(self, body):
        if self.dispatches == 8:
            self.received.append(body)
            self.dispatches += 1
            raise CollectionBlocked("provider_timeout")
        response = super().complete(body)
        return _respond(response, body, "stop" if self.dispatches <= 6 else "get_task_status")


class AfterCancellation(LinkedFake):
    def __init__(self, output, controls, clock, *, cancelled_status=True):
        super().__init__(output, controls, clock)
        self.dispatches = 9
        self.cancelled_status = cancelled_status

    def _request(self, path, *, body=None, authenticated=True):
        assert path == "/generation?id=gen-fixture-cancelled-9" and body is None
        return {
            "data": {
                "model": "moonshotai/kimi-k3-20260715",
                "provider_name": "Wafer",
                "is_byok": False,
                "id": "gen-fixture-cancelled-9",
                "total_cost": str(COST),
                "usage": str(COST),
                "native_tokens_prompt": 1000,
                "native_tokens_completion": 10,
                "cancelled": self.cancelled_status,
            }
        }

    def complete(self, body):
        return _respond(super().complete(body), body, "stop")

    def key_usage(self):
        return Decimal(4) + COST * self.settlements, Decimal(0), self.headroom


@pytest.fixture
def cancelled_inputs(linked_inputs, monkeypatch):  # noqa: F811
    plan, tasks, prior, receipt, audit, approval, controls, clock = linked_inputs
    out = prior.parent / "stopped-linked"
    client = TimeoutDuringSeventhAssignment(out, controls, clock)
    with resume.recovered(plan, tasks, prior, receipt, audit, approval) as (bound, copy):
        checked = resume.checked_segment(client, bound, copy)
        report = resume.collect_linked(plan, tasks, copy, checked, out, client)
    assert report.ending.reason == "provider_timeout"
    assert report.usage.reserved == 9 and report.usage.settled == 8
    journal = out / live.JOURNAL
    journal_sha = digest(journal.read_bytes())
    summary_sha = digest((out / "summary.json").read_bytes())
    candidate = invoice("gen-fixture-cancelled-9")
    receipt_raw = _json_line(
        {
            "request": 9,
            "request_sha256": digest(client.received[-1]),
            "request_bytes": len(client.received[-1]),
            "journal_sha256": journal_sha,
            "generation": candidate.model_dump(mode="json"),
            "cancelled": True,
            "candidate_cost_matches_key_increase": True,
            "retained_policy_response": False,
            "paid_requests_sent": 0,
        }
    )
    attribution = _json_line(
        {
            "linked_journal_sha256": journal_sha,
            "linked_summary_sha256": summary_sha,
            "request_130_candidate_evidence_sha256": digest(receipt_raw),
            "paid_requests_sent": 0,
            "verified_segment_receipts_usd": str(COST * 6),
            "request_130_candidate_charge_usd": str(COST),
            "outside_journal_spend_usd": "0.01",
            "unreconciled_usd": "0.002",
            "key_delta_usd": str(COST * 7 + Decimal("0.012")),
            "cumulative_spend_if_candidate_attributed_usd": str(COST * 9),
        }
    )
    intervening = _json_line(
        {
            "linked_journal_sha256": journal_sha,
            "previous_reconciliation_sha256": digest(attribution),
            "paid_requests_sent": 0,
            "lookup_errors": [],
            "residual_across_combined_windows_usd": "0",
            "intervening_excess_at_preflight_usd": "0.002",
        }
    )
    monkeypatch.setattr(cancelled, "STOPPED_REQUEST", 9)
    monkeypatch.setattr(cancelled, "SETTLED_ACTIONS", 2)
    monkeypatch.setattr(cancelled, "sleep", lambda _: None)
    with closing(sqlite3.connect(journal)) as stopped_db:
        p = cancelled._proposal(
            plan,
            tasks,
            stopped_db,
            report,
            journal_sha,
            summary_sha,
            receipt_raw,
            attribution,
            intervening,
        )
    return plan, tasks, out, candidate, p, clock, client.received[-1]


def test_cancellation_appends_charge_without_advancing_policy(cancelled_inputs, monkeypatch):
    plan, tasks, original, receipt, p, clock, expected = cancelled_inputs
    files = {f.name: f.read_bytes() for f in original.iterdir()}
    target = original.parent / "post-cancellation"
    client = AfterCancellation(
        target, (invoice("gen-fixture-8"), invoice("gen-fixture-7"), receipt), clock
    )
    assert (p.next_request, p.next_policy_action, p.settled_actions_replayed) == (10, 3, 2)
    assert p.first_request_sha256 == digest(expected)
    assert p.prior_budgeted_spend_usd == 9 * COST
    monkeypatch.setattr(cancelled, "APPROVED", digest(_json_line(p.model_dump(mode="json"))))
    with closing(sqlite3.connect(original / live.JOURNAL)) as conn:
        link = cancelled.link_preflight(client, p, conn)
        report = cancelled.collect_linked(plan, tasks, conn, p, link, target, client)
        assert report == live.verify(plan, tasks, target)
    result = report.results[6]
    assert result.assessment is not None
    assert result.assessment.metrics.decoded_actions == 3
    assert result.usage.settled == 4
    assert result.valid_share == 1
    assert client.received[0] == expected
    assert len(client.received) == 6
    assert report.usage.reserved == report.usage.settled == 15
    assert report.usage.cost_usd == 15 * COST and report.held_usd == 0 and report.account_reconciled
    assert {f.name: f.read_bytes() for f in original.iterdir()} == files
    with closing(sqlite3.connect(target / live.JOURNAL)) as db, db:
        assert db.execute("SELECT response,settlement FROM turn WHERE seq=9").fetchone() == (
            None,
            None,
        )
        db.execute("UPDATE turn SET request_bytes=request_bytes+1 WHERE seq=9")
    with pytest.raises(PackError, match="prefix"):
        live.verify(plan, tasks, target)


def test_paid_path_requires_matching_approval_and_unchanged_cancelled_receipt(
    cancelled_inputs, monkeypatch
):
    _, _, original, receipt, p, clock, _ = cancelled_inputs
    target = original.parent / "post-cancellation"
    client = AfterCancellation(
        target,
        (invoice("gen-fixture-8"), invoice("gen-fixture-7"), receipt),
        clock,
        cancelled_status=False,
    )
    with closing(sqlite3.connect(original / live.JOURNAL)) as conn:
        monkeypatch.setattr(cancelled, "APPROVED", None)
        with pytest.raises(CollectionBlocked, match="approval_pending"):
            cancelled.link_preflight(client, p, conn)
        assert not client.checked_metadata
        monkeypatch.setattr(cancelled, "APPROVED", digest(_json_line(p.model_dump(mode="json"))))
        with pytest.raises(CollectionBlocked, match="cancelled_generation_status"):
            cancelled.link_preflight(client, p, conn)
    assert not target.exists() and not client.received


def test_budget_reserves_next_request_without_discarding_cancellation(
    cancelled_inputs, monkeypatch
):
    _, _, original, receipt, p, clock, _ = cancelled_inputs
    assert p.maximum_additional_spend_usd == Decimal(12) - p.prior_budgeted_spend_usd
    target = original.parent / "unused"
    client = AfterCancellation(
        target, (invoice("gen-fixture-8"), invoice("gen-fixture-7"), receipt), clock
    )
    client.headroom = REQUEST_RESERVE_USD - Decimal("0.000001")
    monkeypatch.setattr(cancelled, "APPROVED", digest(_json_line(p.model_dump(mode="json"))))
    with closing(sqlite3.connect(original / live.JOURNAL)) as conn:
        with pytest.raises(CollectionBlocked, match="key_cannot_cover_first_reservation"):
            cancelled.link_preflight(client, p, conn)
    assert not client.received
