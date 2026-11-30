"""Offline Phase B selection, wire parity and failure qualification."""

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from policyshift.dataset import PackError
from policyshift.m17.analysis import analyse
from policyshift.m17.journal import (
    JOURNAL,
    Fixture,
    collect,
    mock_receipt,
    recover_fixture,
    verify_run,
)
from policyshift.m17.phase_b.faults import check_accounting, check_lookup_policy, qualify_faults
from policyshift.m17.phase_b.qualification import _clean
from policyshift.m17.phase_b.scope import (
    PHASE_A_SETTLED,
    RESERVE,
    Headroom,
    fits,
    funding,
    parity,
    scopes,
    select,
)
from policyshift.m17.plan import build_plan, encode
from policyshift.m17.projection import candidate
from policyshift.procedural.pack import build, load_config
from policyshift.procedural.qa import Summary
from policyshift.procedural.spec import digest


@pytest.fixture(scope="module")
def inputs():
    root = Path(__file__).resolve().parents[2]
    pack = build(load_config(root / "configs/generation/procedural-v2.json"))
    qa = Summary(
        dataset_sha256=pack.sha256,
        qa_revision="1" * 64,
        tasks=120,
        pairs=40,
        status="passed",
        counts={"passed": 1560},
        by_gate={},
        artifacts=(),
    )
    route = (root / "configs/experiments/m17-wafer-historical.json").read_bytes()
    plan = build_plan(pack, qa, "2" * 64, route)
    return plan, {c.task.task_id: c for c in pack.cases}


def test_phase_b_uses_exact_order_and_verified_realised_scopes(inputs):
    parent, cases = inputs
    frozen = encode(parent)
    selection = select(parent, cases)
    rows = selection.execution.ordered
    assert rows == parent.ordered[24:72] and len(rows) == 48
    assert len({row.pair_id for row in rows}) == 16
    actual = scopes(selection, cases)
    assert len(actual) == 168 and len([x for x in actual if x.policy_version == 0]) == 48
    assert any(x.changed_recipes for x in actual if x.scenario == "scope_revision")
    assert any(x.newly_hidden_sources for x in actual if x.scenario == "field_minimisation")
    assert any(x.restored_source_access for x in actual if x.scenario == "field_minimisation")
    assert encode(parent) == frozen
    swapped = parent.ordered[:24] + (rows[1], rows[0], *rows[2:]) + parent.ordered[72:]
    with pytest.raises(PackError, match="frozen low/high"):
        select(parent.model_copy(update={"ordered": swapped}), cases)


def test_phase_b_full_fixture_parity_and_pending_preview(inputs, tmp_path):
    parent, cases = inputs
    selection = select(parent, cases)
    plan = selection.execution
    budget = funding(parent, PHASE_A_SETTLED, Decimal(0))
    target = tmp_path / "phase-b"
    declared = budget.proposed_additional_inference_usd
    client = Fixture(plan, headroom=declared)
    collect(plan, cases, target, client, count=48, cap=declared)
    verified = verify_run(plan, cases, target)
    _clean(verified, budget)
    qualified = parity(selection, cases, verified)
    assert qualified.fresh_resets == 48 and qualified.matched_identical_starts == 16
    assert qualified.policy_boundaries == 120
    assert qualified.synthetic_requests == len(client.dispatches)
    assert qualified.version_bound_approvals == 24
    assert qualified.original_lineages_checked
    assert qualified.largest_request_bytes <= parent.settings.max_body_bytes
    assert encode(verified) == encode(verify_run(plan, cases, target))
    analysis = analyse(plan, verified, cases)
    view = candidate(plan, verified, analysis)
    assert view.scored == 48 and view.matched_worlds == 16
    assert verified.source == "synthetic_qa_fixture" and verified.review_status == "review_pending"
    with pytest.raises(FileExistsError):
        collect(plan, cases, target, Fixture(plan), count=48, cap=declared)


def test_scoped_faults_and_late_recovery_are_independently_reproducible(inputs, tmp_path):
    parent, cases = inputs
    plan = select(parent, cases).execution
    budget = funding(parent, PHASE_A_SETTLED, Decimal(0))
    root = tmp_path / "faults"
    outcomes = qualify_faults(plan, cases, root, budget, build=True)
    assert outcomes == qualify_faults(plan, cases, root, budget, build=False)
    by_name = {x.case: x for x in outcomes}
    assert by_name["receipt-unavailable"].held_usd == RESERVE
    assert by_name["receipt-unavailable"].valid_scores == 0
    assert by_name["confirmed-late-receipt"].valid_scores == 3
    assert by_name["confirmed-late-receipt"].held_usd == 0
    assert by_name["invalid-oracle"].unscored_statuses == {"score_invalid": 1, "not_run": 47}
    assert by_name["billed-cancellation"].applied == 0
    assert by_name["low-dedicated-headroom"].dispatched == 0
    assert by_name["external-budget-exhausted"].dispatched == 1


def test_virtual_receipt_schedule_and_accounting(inputs):
    parent, _ = inputs
    lookup = {row.case: row.attempts for row in check_lookup_policy(parent)}
    assert lookup["late-index-return"][-1].elapsed_ms == 715000
    assert lookup["late-index-return"][-1].outcome == "receipt"
    assert len(lookup["receipt-absent"]) == 9 and all(
        row.outcome == "pending" for row in lookup["receipt-absent"]
    )
    assert len(lookup["nonretryable-provider-error"]) == 1
    budget = funding(parent, PHASE_A_SETTLED, Decimal(0))
    assert budget.proposed_additional_inference_usd == Decimal("12.088155828")
    assert budget.overall_headroom_before_fees_usd == Decimal("17.088155828")
    assert budget.approved_new_spend_usd == 0
    assert "unrelated account usage separated" in check_accounting(budget)
    only_one = Headroom(dedicated_key_usd=RESERVE, prepaid_account_usd=RESERVE)
    assert fits(budget, Decimal(0), Decimal(0), only_one)
    assert not fits(budget, Decimal(0), Decimal("0.000000001"), only_one)


@pytest.mark.parametrize("changed", ("digest", "response"))
def test_phase_b_read_only_replay_rejects_tampered_output(inputs, tmp_path, changed):
    parent, cases = inputs
    plan = select(parent, cases).execution
    root = tmp_path / "tamper"
    collect(plan, cases, root, Fixture(plan), count=1, cap=Decimal(12))
    verified = verify_run(plan, cases, root)
    original = (root / JOURNAL).read_bytes()
    first = verified.trace[0].entries[0]
    response = first.response
    assert response is not None
    updates = (
        {"request_sha256": "f" * 64}
        if changed == "digest"
        else {"response": response.model_copy(update={"content": "null"})}
    )
    with sqlite3.connect(root / JOURNAL) as db:
        db.execute(
            "UPDATE turn SET body=? WHERE physical=1", (encode(first.model_copy(update=updates)),)
        )
    modified = (root / JOURNAL).read_bytes()
    with pytest.raises(PackError, match="independent request|stored action"):
        verify_run(plan, cases, root)
    assert modified != original and modified == (root / JOURNAL).read_bytes()


def test_phase_b_continuation_requires_both_exact_prefix_bindings(inputs, tmp_path):
    parent, cases = inputs
    plan = select(parent, cases).execution
    root, next_run = tmp_path / "stopped", tmp_path / "unbound"
    collect(plan, cases, root, Fixture(plan, fault="pending", at=2), count=3, cap=Decimal(12))
    report = verify_run(plan, cases, root)
    raw = (root / JOURNAL).read_bytes()
    for journal, summary in ((report.journal_sha256, "f" * 64), ("f" * 64, digest(encode(report)))):
        with pytest.raises(PackError, match="exact stopped run"):
            recover_fixture(
                plan,
                cases,
                root,
                next_run,
                Fixture(plan),
                expected_journal_sha256=journal,
                expected_report_sha256=summary,
                receipt=mock_receipt(plan, 2),
            )
    assert (root / JOURNAL).read_bytes() == raw and not next_run.exists()
