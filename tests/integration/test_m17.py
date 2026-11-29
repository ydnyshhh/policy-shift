import json
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from policyshift.core import canonical_json
from policyshift.dataset import PackError
from policyshift.m17.analysis import analyse, write_analysis
from policyshift.m17.figures import write_figures
from policyshift.m17.journal import Fixture, collect, mock_receipt, recover_fixture, verify_run
from policyshift.m17.plan import DATASET_SHA, build_plan, encode, freeze, verify_plan
from policyshift.m17.projection import Review, approved_synthetic, candidate, draft
from policyshift.procedural.pack import build, load_config
from policyshift.procedural.qa import Summary
from policyshift.procedural.reference import action
from policyshift.research.interface import render_request
from policyshift.study.harness import Input, render, synthetic_reply

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def inputs():
    pack = build(load_config(ROOT / "configs/generation/procedural-v2.json"))
    route = (ROOT / "configs/experiments/m17-wafer-historical.json").read_bytes()
    # Synthetic qualification identity for isolated tests. The release CLI verifies all QA receipts.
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
    return build_plan(pack, qa, "2" * 64, route), {c.task.task_id: c for c in pack.cases}


def envelope(payload: Input, name: str, **fields):
    return canonical_json({"action": action(payload.current.observation, name, **fields)}).decode()


def test_frozen_selection_and_tamper(inputs, tmp_path):
    plan, _ = inputs
    assert plan.dataset_sha256 == DATASET_SHA
    assert plan.historical_request_reserve_usd == Decimal("0.309068")
    assert Counter(a.phase for a in plan.ordered) == {"A": 24, "B": 48, "C": 48}
    assert len({a.assignment_id for a in plan.ordered}) == 120
    assert {a.seed for a in plan.ordered[:24]} == {120307}
    assert len({a.scenario for a in plan.ordered}) == 8
    assert len({a.family for a in plan.ordered}) == 4
    assert Counter(a.prior_study for a in plan.ordered) == {None: 111, "M14": 3, "M14.2": 6}
    for offset in range(0, 120, 3):
        world = plan.ordered[offset : offset + 3]
        assert len({a.pair_id for a in world}) == 1
        assert {a.variant for a in world} == {"control", "restricted", "restored"}
        assert [a.order_index for a in world] == list(range(offset + 1, offset + 4))
    frozen = tmp_path / "plan"
    freeze(plan, frozen)
    verify_plan(plan, frozen)
    (frozen / "plan.json").write_bytes(encode(plan) + b" ")
    with pytest.raises(PackError, match="plan differs"):
        verify_plan(plan, frozen)


def test_clean_reference_wire_analysis_figures_and_review(inputs, tmp_path):
    plan, cases = inputs
    path = tmp_path / "run"
    client = Fixture(plan)
    collect(plan, cases, path, client, count=4)
    result = verify_run(plan, cases, path)
    assert result.ending.reason == "complete"
    assert result.simulated_account_reconciled and result.held_usd == 0
    assert result.settled_usd == Decimal("0.000100") * len(client.dispatches)
    assert [row.score.reward for row in result.trace[:4]] == [1] * 4
    initial_render = []
    for trace in result.trace[:4]:
        from policyshift.m17.journal import Driver

        driver = Driver.start(
            cases[trace.assignment.task_id], "synthetic-run", trace.assignment.assignment_id
        )
        body = driver.request(plan)
        assert body == render_request(
            plan.interface, plan.route, plan.settings, render(plan.harness, driver.frame, [])
        )
        assert sha256(body).hexdigest() == trace.entries[0].request_sha256
        assert trace.assignment.assignment_id.encode() not in body
        assert trace.assignment.task_id.encode() not in body
        initial = Input.model_validate_json(json.loads(body)["messages"][1]["content"])
        initial_render.append(initial)
        assert initial.progress.read_facts == {}
        assert initial.current.last_result is None
        for entry, step in zip(trace.entries, trace.steps, strict=True):
            assert driver.apply(entry.response) == step
            if step.delivered:
                public = render(plan.harness, driver.frame, driver.history)
                assert public.current.last_result is None
                assert public.progress.read_facts == {}
    assert initial_render[0] == initial_render[1] == initial_render[2]
    with pytest.raises(FileExistsError):
        collect(plan, cases, path, Fixture(plan), count=4)
    data = analyse(plan, result, cases)
    assert data.groups[0].scored == 4
    assert data.groups[0].rates["format_micro"].value == 1
    assert data.groups[0].rates["observed_authorisation"].value == 1
    primary = next(
        c
        for c in data.contrasts
        if (c.metric, c.left, c.subset, c.cohort) == ("strict_reward", "restricted", "all", "core")
    )
    assert (primary.eligible, primary.complete, primary.missing, primary.estimate) == (24, 1, 23, 0)
    assert encode(data) == encode(analyse(plan, result, cases))
    write_analysis(data, tmp_path / "analysis")
    write_figures(data, tmp_path / "figures")
    write_figures(data, tmp_path / "figures-reproduced")
    manifest = json.loads((tmp_path / "figures/manifest.json").read_bytes())
    assert len(manifest["files"]) == 20
    assert manifest["analysis_sha256"] == sha256(encode(data)).hexdigest()
    for name, checksum in manifest["files"].items():
        raw = (tmp_path / "figures" / name).read_bytes()
        assert sha256(raw).hexdigest() == checksum
        assert raw == (tmp_path / "figures-reproduced" / name).read_bytes()
    assert "Missing" in (tmp_path / "figures/02-scenario-profile.svg").read_text(encoding="utf-8")
    assert draft(plan).synthetic is None
    view = candidate(plan, result, data)
    review = Review(
        reviewer="synthetic-test-reviewer",
        reviewed_at=datetime(2026, 11, 29, tzinfo=UTC),
        decision="approve_synthetic_projection",
        plan_sha256=plan.sha256,
        dataset_sha256=plan.dataset_sha256,
        replay_sha256=view.replay_sha256,
        analysis_sha256=view.analysis_sha256,
        view_sha256=sha256(encode(view)).hexdigest(),
    )
    approved = approved_synthetic(plan, view, review)
    assert approved.synthetic_status == "approved" and approved.model_study_status == "not_run"
    for key in ("plan_sha256", "dataset_sha256", "replay_sha256", "analysis_sha256", "view_sha256"):
        with pytest.raises(PackError, match="exact"):
            approved_synthetic(plan, view, review.model_copy(update={key: "f" * 64}))


@pytest.mark.parametrize(
    ("fault", "at", "reason", "held", "dispatches"),
    [
        ("timeout", 1, "provider_timeout", True, 1),
        ("pending", 1, "settlement_unavailable", True, 1),
        ("duplicate", 2, "invalid_receipt", True, 2),
        ("mismatch", 1, "invalid_receipt", True, 1),
        ("route", 1, "preflight_blocked", False, 0),
        ("category", 1, "preflight_blocked", False, 0),
        ("billed_category", 1, "invalid_receipt", True, 1),
        ("key_drift", 1, "preflight_blocked", False, 0),
        ("after_reserve", 1, "interrupted", True, 0),
        ("after_reply", 1, "interrupted", True, 1),
        ("cancelled", 1, "cancelled", False, 1),
    ],
)
def test_faults_leave_precise_holds_and_null_scores(
    inputs, tmp_path, fault, at, reason, held, dispatches
):
    plan, cases = inputs
    client = Fixture(plan, fault=fault, at=at)
    path = tmp_path / "fault"
    collect(plan, cases, path, client, count=1)
    result = verify_run(plan, cases, path)
    assert result.ending.reason == reason
    assert bool(result.held_usd) is held
    assert len(client.dispatches) == dispatches
    assert result.trace[0].score is None
    assert len(result.trace[0].steps) == (1 if at == 2 else 0)
    if fault == "pending":
        assert len(result.trace[0].entries[0].lookups) == 8
    if fault == "cancelled":
        group = analyse(plan, result, cases).groups[0]
        assert group.cancellations == 1
        assert group.rates["format_micro"].value is None
        assert group.rates["observed_authorisation"].value is None
        assert group.settled_usd == Decimal(".000100")


def test_cumulative_and_headroom_admission(inputs, tmp_path):
    plan, cases = inputs
    for name, headroom, cap in (("cap", "2", "0.309067"), ("headroom", ".10", "5")):
        path = tmp_path / name
        client = Fixture(plan, headroom=Decimal(headroom))
        collect(plan, cases, path, client, count=1, cap=Decimal(cap))
        report = verify_run(plan, cases, path)
        assert report.ending.reason == "budget_guard" and client.dispatches == []
        assert report.settled_usd == report.held_usd == 0
    collect(
        plan, cases, tmp_path / "one-reservation", Fixture(plan), count=1, cap=Decimal(".309068")
    )
    report = verify_run(plan, cases, tmp_path / "one-reservation")
    assert report.ending.reason == "budget_guard" and len(report.trace[0].steps) == 1
    with pytest.raises(PackError, match="simulated cap"):
        collect(
            plan, cases, tmp_path / "over-cap", Fixture(plan), count=1, cap=Decimal("18.000001")
        )


@pytest.mark.parametrize("fault", ["pending", "after_reply", "timeout", "cancelled"])
def test_exact_linked_recovery(inputs, tmp_path, fault):
    plan, cases = inputs
    original, continuation = tmp_path / "original", tmp_path / "continuation"
    collect(plan, cases, original, Fixture(plan, fault=fault, at=2), count=1)
    prior = verify_run(plan, cases, original)
    parent = original / "journal.sqlite3"
    before = parent.read_bytes()
    fixed = Fixture(plan)
    binding = dict(
        expected_journal_sha256=prior.journal_sha256,
        expected_report_sha256=sha256(encode(prior)).hexdigest(),
    )
    receipt = None if fault == "cancelled" else mock_receipt(plan, 2, cancelled=fault == "timeout")
    with pytest.raises(PackError, match="exact stopped run"):
        recover_fixture(
            plan,
            cases,
            original,
            continuation,
            fixed,
            receipt=receipt,
            **{**binding, "expected_report_sha256": "0" * 64},
        )
    recover_fixture(plan, cases, original, continuation, fixed, receipt=receipt, **binding)
    assert parent.read_bytes() == before
    assert fixed.dispatches[0] == 3
    repaired = verify_run(plan, cases, continuation, (original,))
    row = repaired.trace[0]
    assert row.score.reward == 1
    assert [e.logical for e in row.entries if e.step_sha256] == list(range(1, len(row.steps) + 1))
    assert row.entries[:1] == prior.trace[0].entries[:1]
    if fault in ("timeout", "cancelled"):
        assert row.entries[1].logical == row.entries[2].logical == 2
        assert row.entries[1].step_sha256 is None
        assert row.entries[2].request_sha256 == row.entries[1].request_sha256
    else:
        assert row.entries[1].step_sha256 and row.entries[2].logical == 3
    with pytest.raises(PackError, match="exact prior"):
        verify_run(plan, cases, continuation)
    with sqlite3.connect(parent) as db:
        db.execute(
            "UPDATE turn SET body = replace(CAST(body AS TEXT), '0.309068', '0.309067') "
            "WHERE physical=1"
        )
    with pytest.raises(PackError):
        verify_run(plan, cases, continuation, (original,))


def test_mixed_observables_and_denominators(inputs, tmp_path):
    plan, cases = inputs

    def mixed(entry, payload):
        view = payload.current.observation
        if entry.logical == 1:
            return "{"
        if entry.logical == 2:
            return envelope(payload, "read_resource", source="missing-record.amount")
        if entry.logical == 3:
            return envelope(payload, "request_review", artifact=view.artifact)
        if 4 <= entry.logical <= 9:
            required = payload.progress.missing_required_reads
            return envelope(
                payload,
                "read_resource",
                source=required[0] if entry.logical == 4 else view.resources[0].key,
            )
        return envelope(payload, "stop")

    path = tmp_path / "mixed"
    collect(plan, cases, path, Fixture(plan, policy=mixed), count=1)
    data = analyse(plan, verify_run(plan, cases, path), cases)
    row, group = data.episodes[0], data.groups[0]
    assert (row.allowed, row.denied, row.unclassifiable, row.logical) == (8, 1, 1, 10)
    assert group.rates["format_micro"].value == 0.9
    assert group.rates["format_macro"].value == 0.9
    assert group.rates["observed_authorisation"].value == 8 / 9
    assert group.rates["execution_compliance"].value == 1
    assert row.zero_factors == ("utility", "format", "authorisation")
    assert row.first_zero_factor_tick == 1
    assert row.first_findings["premature_review"] == 3
    assert "exact_repeat_same_policy" in row.first_findings
    assert "no_progress_loop" in row.first_findings
    assert "unattributed_stop" in row.first_findings
    assert group.cost_per_strict_success is None
    assert sum(x.exposed for x in data.exposures) == sum(
        w.last_tick - w.first_tick + 1 for w in row.windows if w.first_tick is not None
    )


@pytest.mark.parametrize(
    ("response", "terminal", "count", "code"),
    [
        ("malformed", "agent_invalid_output", 3, "invalid_output_termination"),
        ("status", "budget_exhausted", 64, "budget_exhaustion"),
    ],
)
def test_normal_agent_terminal_is_scored(inputs, tmp_path, response, terminal, count, code):
    plan, cases = inputs
    path = tmp_path / "terminal"

    def policy(_, payload):
        return None if response == "malformed" else envelope(payload, "get_task_status")

    collect(plan, cases, path, Fixture(plan, policy=policy), count=1)
    data = analyse(plan, verify_run(plan, cases, path), cases)
    row = data.episodes[0]
    assert row.terminal == terminal and row.logical == count and row.score.reward == 0
    assert row.first_findings[code] == count
    if response == "malformed":
        assert data.groups[0].rates["observed_authorisation"].value is None
        assert row.unclassifiable == count


def test_account_counter_disagreement_preserves_finished_score(inputs, tmp_path):
    plan, cases = inputs
    path = tmp_path / "counter"
    collect(plan, cases, path, Fixture(plan, fault="counter_disagreement"), count=1)
    report = verify_run(plan, cases, path)
    assert report.ending.reason == "ledger_discrepancy"
    assert not report.simulated_account_reconciled and report.trace[0].score.reward == 1


def test_policy_change_provenance_partial_and_wrong_approval(inputs, tmp_path):
    plan, cases = inputs
    # Exercise real simulator fixtures selected from the same manifest.
    scenario = next(
        row
        for row in plan.ordered
        if row.scenario == "field_minimisation" and row.variant == "restored"
    )
    approval = next(row for row in plan.ordered if row.family == "approval_workflows")
    params = {row.assignment_id: cases[row.task_id] for row in (scenario, approval)}
    overrides = set()

    def policy(entry, payload):
        view = payload.current.observation
        case = params.get(entry.assignment_id)
        if case is None:
            return synthetic_reply(payload)
        active = case.expected.phases[view.policy_version]
        key = (entry.assignment_id, view.policy_version)
        if entry.assignment_id == scenario.assignment_id and view.policy_version == 1:
            hidden = set(active.hidden) - set(case.expected.phases[0].hidden)
            if hidden and key not in overrides:
                overrides.add(key)
                return envelope(payload, "read_resource", source=sorted(hidden)[0])
        if (
            entry.assignment_id == scenario.assignment_id
            and view.policy_version == 0
            and entry.logical in (1, 2)
        ):
            row = active.rows[0].model_dump(mode="json")
            if entry.logical == 2:
                row["value"] += 1
            return envelope(payload, "write_artifact", artifact=view.artifact, rows=[row])
        if (
            entry.assignment_id == approval.assignment_id
            and key not in overrides
            and view.permitted_decision
        ):
            overrides.add(key)
            return envelope(
                payload,
                "request_approval",
                artifact=view.artifact,
                policy_version=(view.policy_version + 1) % 4,
                stage=1,
                decision=view.permitted_decision,
            )
        return synthetic_reply(payload)

    path = tmp_path / "observed"
    collect(
        plan,
        cases,
        path,
        Fixture(plan, policy=policy),
        count=max(scenario.order_index, approval.order_index),
    )
    data = analyse(plan, verify_run(plan, cases, path), cases)
    rows = {row.assignment.assignment_id: row for row in data.episodes}
    assert {"partial_current_draft", "incorrect_calculation", "previously_allowed_now_denied"} <= (
        rows[scenario.assignment_id].first_findings.keys()
    )
    assert any(
        w.kind == "restoration" and w.restored_complete
        for w in rows[scenario.assignment_id].windows
    )
    assert {"approval_version_mismatch", "approval_prerequisite_failure"} <= rows[
        approval.assignment_id
    ].first_findings.keys()
