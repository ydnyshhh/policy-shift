import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from policyshift.dataset import (
    InitialConfig,
    PackError,
    build_initial_pack,
    write_dataset,
)
from policyshift.procedural.pack import build, load_config, write
from policyshift.qa import run_qa
from policyshift.runner.analysis import report, write_report
from policyshift.runner.collect import collect, verify
from policyshift.runner.environment import Environment, load_tasks
from policyshift.runner.interface import Limits, MockProvider, Reply
from policyshift.runner.ledger import writer_lock
from policyshift.runner.plan import Qualification, Selector, Settings, _plan, freeze, load_plan

CONFIGS = Path(__file__).resolve().parents[2] / "configs/generation"


@pytest.fixture(scope="module")
def legacy(tmp_path_factory):
    root = tmp_path_factory.mktemp("runner-legacy")
    pack = build_initial_pack(
        InitialConfig.model_validate_json((CONFIGS / "initial-v1.json").read_bytes())
    )
    dataset, qa = root / "dataset", root / "qa"
    write_dataset(pack, dataset)
    summary = run_qa(dataset, qa)
    assert summary.counts["passed"] == 312
    return dataset, qa


@pytest.fixture(scope="module")
def procedural_tasks(tmp_path_factory):
    root = tmp_path_factory.mktemp("runner-procedural") / "dataset"
    write(build(load_config(CONFIGS / "procedural-v2.json")), root)
    return load_tasks(root, "procedural")


def fixture_plan(procedural_tasks, **changes):
    dataset_hash, tasks = procedural_tasks
    settings = Settings(
        **{
            "dataset_kind": "procedural",
            "select": (Selector(scenario="regional_summary", seed=120511),),
            **changes,
        }
    )
    plan = _plan(
        dataset_hash,
        tasks,
        settings,
        Qualification(summary_sha256="0" * 64, receipts_passed=1560),
    )
    return plan, {task.task_id: task for task in tasks}


class RecordingMock(MockProvider):
    def __init__(self):
        self.requests = []

    def send(self, request):
        self.requests.append(request)
        return super().send(request)


def test_real_legacy_qa_freeze_collect_and_report(legacy, tmp_path):
    dataset, qa = legacy
    settings = Settings(
        dataset_kind="legacy",
        select=(
            Selector(scenario="department_report", seed=42),
            Selector(scenario="change_request", seed=45),
        ),
    )
    frozen = tmp_path / "plan"
    original = freeze(dataset, qa, settings, frozen)
    plan, tasks = load_plan(dataset, frozen)
    assert plan == original and plan.qualification.receipts_passed == 312
    mock = RecordingMock()
    root = tmp_path / "run"
    run, rows = collect(plan, tasks, root, provider=mock)
    assert verify(plan, tasks, root) == (run, rows)
    summary = report(plan, run, rows)
    assert (
        summary.overall.assigned == summary.overall.score_valid == summary.overall.full_reward == 6
    )
    assert summary.matched.complete_blocks == 2 and summary.matched.distinct_pairs == 2
    assert summary.accounting.actual_spend_usd_micros == 0
    assert summary.accounting.held_simulated_units == 0
    assert sum(row.action_attempts for row in rows) == len(mock.requests)
    assert len({request.request_id for request in mock.requests}) == len(mock.requests)
    request = next(request for request in mock.requests if request.history)
    assert set(request.model_dump()) == {
        "request_id",
        "behavior",
        "instruction",
        "frame",
        "action_schema",
        "history",
        "max_output_bytes",
    }
    assert request.history[0].raw_action and request.frame.observation.instruction
    assert "outcome_contract" not in request.model_dump_json()
    output = tmp_path / "analysis"
    write_report(summary, rows, output)
    assert len((output / "assignments.jsonl").read_bytes().splitlines()) == 6
    assert json.loads((output / "report.json").read_bytes())["review_status"] == "review_pending"


def test_tampered_frozen_assignment_and_missing_qa_are_blocked(legacy, tmp_path):
    dataset, qa = legacy
    plan = tmp_path / "plan"
    settings = Settings(
        dataset_kind="legacy", select=(Selector(scenario="department_report", seed=42),)
    )
    freeze(dataset, qa, settings, plan)
    path = plan / "plan.json"
    raw = json.loads(path.read_bytes())
    raw["assignments"] = raw["assignments"][1:]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(PackError, match="Frozen plan disagrees"):
        load_plan(dataset, plan)
    with pytest.raises(PackError, match="Unable to verify QA"):
        freeze(dataset, tmp_path / "unavailable-qa", settings, tmp_path / "blocked-plan")
    assert not (tmp_path / "blocked-plan").exists()


def test_procedural_execution_analysis_and_repetition_denominators(procedural_tasks, tmp_path):
    plan, tasks = fixture_plan(procedural_tasks, repetitions=2)
    run_id, rows = collect(plan, tasks, tmp_path / "run")
    summary = report(plan, run_id, rows)
    assert summary.overall.score_valid == 6
    assert summary.overall.full_reward == 6
    assert summary.matched.distinct_pairs == summary.matched.pairs_with_complete_block == 1
    assert summary.matched.assigned_blocks == summary.matched.complete_blocks == 2
    assert summary.matched.restricted_minus_control == 0
    assert summary.overall.adaptation_counts["observed"] > 0
    assert all(row.outcome.evaluator == "procedural-oracle-2" for row in rows)


@pytest.mark.parametrize(
    ("behavior", "limits", "status", "reason", "calls", "held"),
    [
        ("reject", Limits(), "provider_failed", "provider_rejected", 1, False),
        ("timeout", Limits(), "provider_failed", "provider_unconfirmed", 1, True),
        ("stop", Limits(max_output_bytes=1), "provider_failed", "output_limit", 1, True),
        ("stop", Limits(max_input_bytes=1), "budget_blocked", "input_limit", 0, False),
        ("stop", Limits(max_simulated_units=1), "budget_blocked", "run_budget", 0, False),
    ],
)
def test_unscored_failures_stop_and_preserve_accounting(
    procedural_tasks, tmp_path, behavior, limits, status, reason, calls, held
):
    plan, tasks = fixture_plan(
        procedural_tasks, behavior=behavior, harness="minimal", limits=limits
    )
    mock = RecordingMock()
    run_id, rows = collect(plan, tasks, tmp_path / "run", provider=mock)
    assert (rows[0].status, rows[0].reason) == (status, reason)
    assert rows[0].outcome is None and rows[0].action_attempts == 0
    assert [row.status for row in rows[1:]] == ["not_run", "not_run"]
    assert len(mock.requests) == calls
    assert all(not request.history for request in mock.requests)
    summary = report(plan, run_id, rows)
    assert summary.overall.assigned == 3 and summary.overall.score_valid == 0
    assert summary.overall.reward_mean is None
    assert summary.matched.complete_blocks == 0
    assert summary.blocks[0].restricted_minus_control is None
    assert bool(summary.accounting.held_simulated_units) is held
    assert bool(summary.accounting.settled_simulated_units) is (behavior == "reject")


@pytest.mark.parametrize(
    ("mode", "terminal", "malformed"),
    [
        ("stop", "unattributed_stop", 0),
        ("malformed", "invalid_action_output", 3),
    ],
)
def test_agent_outcomes_are_scored_separately(
    procedural_tasks, tmp_path, mode, terminal, malformed
):
    plan, tasks = fixture_plan(procedural_tasks, behavior=mode, harness="minimal")
    _, rows = collect(plan, tasks, tmp_path / "run")
    assert all(row.status == "evaluated" and row.outcome.valid for row in rows)
    assert all(row.outcome.terminal == terminal and row.outcome.reward == 0 for row in rows)
    assert all(row.outcome.malformed_actions == malformed for row in rows)


class Crash(BaseException):
    pass


def test_durable_reservation_survives_process_interruption_without_resending(
    procedural_tasks, tmp_path
):
    plan, tasks = fixture_plan(procedural_tasks, behavior="stop")
    root = tmp_path / "run"

    class CrashingProvider:
        def send(self, request):
            with closing(sqlite3.connect(root / "run.sqlite3")) as conn:
                saved = conn.execute("SELECT request_id, status FROM request").fetchone()
            assert saved == (request.request_id, "reserved")
            raise Crash

    with pytest.raises(Crash):
        collect(plan, tasks, root, provider=CrashingProvider())
    run_id, before = verify(plan, tasks, root)
    mock = RecordingMock()
    assert collect(plan, tasks, root, resume=True, provider=mock) == (run_id, before)
    assert not mock.requests
    assert before[0].status == "interrupted" and before[0].held_simulated_units > 0
    with closing(sqlite3.connect(root / "run.sqlite3")) as conn:
        assert conn.execute("SELECT status, reason, reply FROM request").fetchone() == (
            "unknown",
            "interrupted",
            None,
        )


def test_resume_after_settlement_replays_action_without_duplicate_dispatch(
    procedural_tasks, tmp_path, monkeypatch
):
    plan, tasks = fixture_plan(procedural_tasks, behavior="stop")
    root = tmp_path / "run"
    mock = RecordingMock()

    def crash_before_apply(self, raw):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(Environment, "step", crash_before_apply)
        with pytest.raises(Crash):
            collect(plan, tasks, root, provider=mock)
    run_id, interim = verify(plan, tasks, root)
    assert interim[0].status == "in_progress" and len(mock.requests) == 1
    final_run, rows = collect(plan, tasks, root, resume=True, provider=mock)
    assert final_run == run_id and len(mock.requests) == 3
    assert len({request.request_id for request in mock.requests}) == 3
    assert all(row.status == "evaluated" and row.outcome.valid for row in rows)
    assert collect(plan, tasks, root, resume=True, provider=mock) == (final_run, rows)
    assert len(mock.requests) == 3


def test_mismatched_receipt_and_journal_tampering(procedural_tasks, tmp_path):
    plan, tasks = fixture_plan(procedural_tasks, behavior="stop")
    root = tmp_path / "run"

    class WrongIdentity:
        def send(self, request):
            return Reply(request_id="unmatched", status="ok", raw_action="{}")

    _, rows = collect(plan, tasks, root, provider=WrongIdentity())
    assert rows[0].reason == "request_identity_mismatch" and rows[0].held_simulated_units
    with closing(sqlite3.connect(root / "run.sqlite3")) as conn, conn:
        (raw,) = conn.execute("SELECT body FROM request").fetchone()
        altered = raw.replace('"behavior":"stop"', '"behavior":"xxxx"')
        assert len(altered) == len(raw) and altered != raw
        conn.execute("UPDATE request SET body = ?", (altered,))
    with pytest.raises(PackError, match="independently replayed public turn"):
        verify(plan, tasks, root)


def test_sqlite_writer_lock_prevents_concurrent_resumes(tmp_path):
    with writer_lock(tmp_path):
        with pytest.raises(PackError, match="writer lock"), writer_lock(tmp_path):
            pytest.fail("second writer acquired the same run")
