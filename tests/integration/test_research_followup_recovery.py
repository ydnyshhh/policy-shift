import json
from decimal import Decimal
from pathlib import Path

import pytest
from test_research_followup import historical, pack  # noqa: F401
from test_research_followup_live import COST, FakeClient, invoice, launch_inputs  # noqa: F401

from policyshift.core import canonical_json
from policyshift.dataset import PackError, _json_line
from policyshift.procedural.spec import digest
from policyshift.research import followup_live as live
from policyshift.research import followup_recovery as recovery
from policyshift.study_live.settlement import SettlementPending


class DelayedSecondReceipt(FakeClient):
    def complete(self, body):
        response = super().complete(body)
        observed = json.loads(json.loads(body)["messages"][1]["content"])["current"]["observation"]
        response["choices"][0]["message"]["content"] = canonical_json(
            {
                "action": {
                    "actor": observed["actor"],
                    "purpose": observed["purpose"],
                    "operation": "stop",
                }
            }
        ).decode()
        return response

    def generation(self, generation_id):
        if generation_id == "gen-fixture-2":
            raise SettlementPending(generation_id, 8, {"status": 404})
        return super().generation(generation_id)


@pytest.fixture
def stopped(launch_inputs, monkeypatch):  # noqa: F811
    plan, tasks, root, controls, clock = launch_inputs
    client = DelayedSecondReceipt(root, controls, clock)
    before = live.collect(
        plan, tasks, root, client, live.preflight(client, controls), source="synthetic_qa_fixture"
    )
    assert before.usage.reserved == 2 and before.usage.settled == 1
    monkeypatch.setattr(recovery, "ORIGINAL_REQUESTS", 2)
    return plan, tasks, root, before


def _evidence(root: Path, before, gap):
    synced = COST * 2
    journal = digest((root / live.JOURNAL).read_bytes())
    summary = digest((root / "summary.json").read_bytes())
    receipt = recovery.LateReceipt(
        schema_version="m14.2-read-only-reconciliation-v1",
        source="synthetic_qa_fixture",
        review_status="review_pending",
        plan_sha256=before.plan_sha256,
        original_journal_sha256=journal,
        original_summary_sha256=summary,
        request_seq=2,
        assignment=before.results[1].cell.assignment.id,
        settlement=invoice("gen-fixture-2"),
        reconciled_spend_usd=synced,
        key_usage_delta_usd=synced + gap,
        key_remaining_usd=Decimal(20),
        account_reconciled=gap == 0,
        held_usd=Decimal(0),
        paid_requests_sent_by_reconciliation=0,
    )
    receipt_path = root.parent / "late.json"
    receipt_path.write_bytes(_json_line(receipt.model_dump(mode="json")))
    audit = recovery.BillingAudit(
        schema_version="m14.2-usage-audit-v1",
        source="synthetic_qa_fixture",
        review_status="review_pending",
        observed_at_utc="2026-11-28T20:15:20Z",
        plan_sha256=before.plan_sha256,
        journal_sha256=journal,
        reconciliation_sha256=digest(receipt_path.read_bytes()),
        key_usage_after_usd=Decimal(1) + synced + gap,
        key_byok_after_usd=Decimal(0),
        key_remaining_usd=Decimal(20),
        key_usage_delta_usd=synced + gap,
        verified_generation_spend_usd=synced,
        unattributed_usd=gap,
        activity_http_status=403,
        rechecked=tuple(
            {"request": number, "invoice": invoice(f"gen-fixture-{number}").model_dump(mode="json")}
            for number in (1, 2)
        ),
        errors=(),
        paid_requests_sent=0,
    )
    audit_path = root.parent / "audit.json"
    audit_path.write_bytes(_json_line(audit.model_dump(mode="json")))
    return receipt_path, audit_path


@pytest.mark.parametrize("gap", [Decimal("0.05"), Decimal(0)])
def test_prepare_preserves_stopped_journal_and_binds_next_request(stopped, gap):
    plan, tasks, root, before = stopped
    receipt, audit = _evidence(root, before, gap)
    before_files = {p.name: p.read_bytes() for p in root.iterdir()}
    output = root.parent / "proposal"
    proposal = recovery.prepare(plan, tasks, root, receipt, audit, output)
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before_files
    assert proposal.source == "synthetic_qa_fixture"
    assert proposal.approval_status == "pending" and proposal.paid_requests_sent == 0
    assert proposal.billing_status == ("unreconciled" if gap else "matched")
    assert proposal.unattributed_usd == gap
    assert proposal.verified_spend_usd == COST * 2
    assert proposal.remaining_cap_based_on_receipts_usd == Decimal(12) - COST * 2
    assert proposal.provisional_remaining_cap_including_unattributed_usd == (
        Decimal(12) - COST * 2 - gap
    )
    assert proposal.next_request.ordinal == 3 and proposal.next_request.logical_action == 1
    assert proposal.next_request.cell == plan.assignments[2]
    assert (
        proposal.remaining == plan.assignments[2:] and proposal.maximum_additional_requests == 640
    )
    assert proposal.preserved_run_id == before.run_id
    replayed = live.Report.model_validate_json((output / "replayed-prefix.json").read_bytes())
    assert replayed.usage.settled == 2 and replayed.held_usd == 0
    with pytest.raises(FileExistsError):
        recovery.prepare(plan, tasks, root, receipt, audit, output)


def test_recovery_rejects_unverified_activity_or_changed_receipt(stopped):
    plan, tasks, root, before = stopped
    receipt, audit = _evidence(root, before, Decimal("0.05"))
    saved = json.loads(audit.read_bytes())
    for change in [
        {**saved, "key_usage_delta_usd": "0.0002", "unattributed_usd": "0"},
        {**saved, "rechecked": [saved["rechecked"][0], saved["rechecked"][0]]},
        {**saved, "source": "openrouter_read_only_metadata"},
    ]:
        audit.write_bytes(_json_line(change))
        with pytest.raises(PackError):
            recovery.prepare(plan, tasks, root, receipt, audit, root.parent / "unapproved")
        assert not (root.parent / "unapproved").exists()
