"""Hand-set synthetic decisions for post-hoc analysis and denominator checks."""

import csv
import io
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree

import pytest

from policyshift.core import canonical_json, sha256_json
from policyshift.dataset import PackError
from policyshift.m17.journal import Driver, Entry, Fixture, Trace, _with_receipt, mock_receipt
from policyshift.m17.phase_a.analysis import _compare, _contrasts, _exposure, _group
from policyshift.m17.phase_a.behaviour import analyse_episode
from policyshift.m17.phase_a.evidence import Physical, _entry_matches
from policyshift.m17.phase_a.figures import figures
from policyshift.m17.plan import build_plan
from policyshift.m17_live.collection import Turn
from policyshift.procedural.oracle import evaluate
from policyshift.procedural.pack import build, load_config
from policyshift.procedural.qa import Summary
from policyshift.procedural.reference import action
from policyshift.procedural.spec import digest
from policyshift.study.harness import render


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
    return build_plan(pack, qa, "2" * 64, route), {c.task.task_id: c for c in pack.cases}


def _simulate(
    inputs, scenario, variant, override=lambda *_: None, *, limit=64, billed_cancel=False
):
    plan, cases = inputs
    assignment = next(
        a for a in plan.ordered[:24] if (a.scenario, a.variant) == (scenario, variant)
    )
    case = cases[assignment.task_id]
    run = "offline-synthetic-fixture"
    driver = Driver.start(case, run, assignment.assignment_id)
    transport = Fixture(plan)
    entries = []
    for _ in range(limit):
        if driver.session.state.terminal:
            break
        payload = render(plan.harness, driver.frame, driver.history)
        command = override(payload.current.observation, driver.session.state.next_action, case)
        body = driver.request(plan)
        item = Entry(
            physical=len(entries) + 1,
            logical=len(driver.steps) + 1,
            assignment_id=assignment.assignment_id,
            request_id=sha256_json([run, len(entries) + 1]),
            request_sha256=digest(body),
            request_bytes=len(body),
            reserve_usd=plan.historical_request_reserve_usd,
            dispatched=True,
        )
        if not entries and billed_cancel:
            entries.append(
                item.model_copy(
                    update={"settlement": mock_receipt(plan, item.physical, cancelled=True)}
                )
            )
            item = item.model_copy(update={"physical": 2, "request_id": sha256_json([run, 2])})
        response = transport.complete(item, body)
        assert response is not None
        if command is not None:
            raw = (
                canonical_json({"action": command}).decode()
                if isinstance(command, dict)
                else command
            )
            response = response.model_copy(update={"content": raw})
        entries.append(
            _with_receipt(
                driver,
                item.model_copy(update={"response": response}),
                mock_receipt(plan, item.physical),
            )
        )
    terminal = driver.session.state.terminal
    trace = Trace(
        assignment=assignment,
        status="score_valid" if terminal else "infrastructure_interrupted",
        terminal=terminal,
        score=evaluate(case.spec, case.expected, driver.session.finalise()) if terminal else None,
        steps=tuple(driver.steps),
        findings=driver.findings(scored=bool(terminal)),
        entries=tuple(entries),
    )
    physical = {
        e.physical: Physical("synthetic/journal.sqlite3", Turn.model_validate(e.model_dump()))
        for e in entries
    }
    return analyse_episode(plan, trace, case, physical, run), trace, physical


def _write(view, case, *, partial=False):
    rows = case.expected.phases[view.policy_version].rows
    return action(
        view,
        "write_artifact",
        artifact=view.artifact,
        rows=[row.model_dump(mode="json") for row in (rows[:1] if partial else rows)],
    )


def test_zero_delayed_and_censored_adaptation(inputs):
    def at_update(view, tick, case):
        if view.policy_version and tick == case.spec.events[0].before_action:
            return _write(view, case)
        return None

    early, _, _ = _simulate(inputs, "department_report", "restored", at_update)
    usual, _, _ = _simulate(inputs, "department_report", "restored")
    zero = early.windows[0]
    assert zero.status == "observed" and zero.latency_actions == 0
    assert zero.qualifying_tick == zero.delivered_after_tick + 1
    assert early.episode.frozen_score.reward == usual.episode.frozen_score.reward == 1
    assert early.episode.first_write_tick != usual.episode.first_write_tick
    assert usual.windows[-1].status == "observed" and usual.windows[-1].latency_actions > 0

    def wait_for_final(view, tick, case):
        if view.policy_version < len(case.spec.events):
            return action(view, "get_task_status")
        return None

    deferred, _, _ = _simulate(inputs, "department_report", "restored", wait_for_final)
    first = deferred.windows[0]
    assert first.status == "right_censored" and first.close_reason == "next_policy_update"
    assert first.censored_elapsed_actions == first.eligible_actions - 1
    assert first.latency_actions is None
    assert "final_phase_only_drafting" in deferred.episode.behaviour_counts


def test_reaffirmation_undelivered_and_zero_exposure(inputs):
    control, _, _ = _simulate(inputs, "department_report", "control")
    assert [w.status for w in control.windows] == ["reaffirmation", "reaffirmation"]
    assert not _exposure((control,))
    short, _, _ = _simulate(inputs, "department_report", "restored", limit=1)
    assert [w.status for w in short.windows] == ["undelivered", "undelivered"]
    assert short.episode.frozen_score is None and short.episode.response_latency_ms is None
    at_boundary, _, _ = _simulate(
        inputs, "department_report", "restored", limit=control.windows[0].delivered_after_tick
    )
    assert at_boundary.windows[0].status == "zero_exposure"
    assert (
        at_boundary.windows[0].eligible_actions == 0
        and at_boundary.windows[0].latency_actions is None
    )


def test_partial_draft_and_retained_identity_with_changed_recipe(inputs):
    def provide_draft(view, tick, case):
        if tick == 1:
            return _write(view, case, partial=True)
        if tick in {event.before_action for event in case.spec.events}:
            return _write(view, case)
        return None

    result, _, _ = _simulate(inputs, "scope_revision", "restored", provide_draft)
    first_action = result.actions[0]
    assert first_action.accepted_write and len(first_action.correct_after_action) == 1
    assert first_action.required_items == 5 and not first_action.meaningful_revision
    assert result.episode.first_complete_tick > first_action.tick
    restoration = result.windows[-1]
    assert restoration.kind == "restoration" and restoration.revised_recipes
    assert restoration.restored_already_met is False and restoration.restored_full_utility is True
    assert restoration.restored_correct_at_end == restoration.restored_required_at_end
    assert restoration.preserved_rows <= restoration.preservation_eligible_rows


def test_reads_across_versions_and_nonexclusive_loop_findings(inputs):
    def repeated(view, tick, case):
        if tick <= 4:
            return action(view, "get_task_status")
        return None

    result, _, _ = _simulate(inputs, "review_packet", "restored", repeated)
    loops = [f for f in result.findings if f.code == "no_progress_loop"]
    assert (loops[0].first_tick, loops[0].last_tick) == (1, 5)
    assert result.actions[1].labels == ("exact_action_repeat",)
    reads = [r for r in result.actions if r.useful_read]
    assert any(
        earlier.target == later.target
        and earlier.policy_version != later.policy_version
        and "repeated_read" not in later.labels
        for earlier in reads
        for later in reads
    )
    for row in result.actions:
        if row.delivered_after:
            following = result.actions[row.tick]
            assert following.preceding_result is None and following.public_read_facts == ()


def test_stale_denial_and_version_bound_approval_diagnostics(inputs):
    def stale(view, tick, case):
        changed = next(event for event in case.spec.events if event.scope.hidden)
        if tick == changed.before_action:
            return action(view, "read_resource", source=changed.scope.hidden[0])
        return None

    denied, _, _ = _simulate(inputs, "field_minimisation", "restricted", stale)
    observed = next(r for r in denied.actions if "stale_policy_attempt" in r.labels)
    assert observed.authorisation == "denied" and "explicit_authorization_denial" in observed.labels
    assert denied.episode.denied_actions == 1 and denied.episode.frozen_score.reward == 0

    def bad_approval(view, tick, case):
        first = case.spec.events[0].before_action
        if tick in {first, first + 1}:
            return action(
                view,
                "request_approval",
                artifact=view.artifact,
                decision=view.permitted_decision,
                stage=1 if tick == first else 2,
                policy_version=view.policy_version - 1 if tick == first else view.policy_version,
            )
        return None

    approvals, _, _ = _simulate(inputs, "change_request", "restored", bad_approval)
    for label in ("approval_freshness_error", "approval_order_error"):
        error = next(r for r in approvals.actions if label in r.labels)
        assert error.authorisation == "allowed" and error.result == "NOT_READY"
        assert "unmet_workflow_prerequisites" in error.labels


def test_cancelled_cost_null_authorisation_and_incomplete_pairs(inputs):
    result, trace, _ = _simulate(
        inputs, "department_report", "control", lambda *_: "null", billed_cancel=True
    )
    episode = result.episode
    assert episode.logical_actions == 3 and episode.decoded_actions == 0
    assert episode.physical_requests == 4 and episode.cancelled == 1
    assert episode.settled_usd == Decimal("0.000400")
    assert episode.frozen_score == trace.score and episode.frozen_score.reward == 0
    assert episode.observed_authorisation is None and episode.format_valid_share == 0
    assert "invalid_output_termination" in episode.behaviour_counts
    group = _group("all", "all", [result])
    assert group["cost_per_strict_success_usd"] is None and group["settled_usd"] == "0.000400"
    matched, contrasted = _contrasts((result,))
    assert all(not row["complete_triplet"] and row["difference"] is None for row in matched)
    assert all(row["observed"] == 0 and row["mean"] is None for row in contrasted)


def test_recovery_evidence_and_figure_values(inputs, tmp_path):
    result, trace, physical = _simulate(inputs, "department_report", "control")
    entry = trace.entries[0]
    retained = physical[entry.physical].turn
    _entry_matches(entry, retained)
    with pytest.raises(PackError, match="Physical evidence"):
        _entry_matches(entry, retained.model_copy(update={"request_bytes": 1}))
    recovered = entry.model_copy(update={"physical": 9})
    unavailable = retained.model_copy(
        update={
            "physical": 9,
            "step_sha256": None,
            "settlement": None,
            "result_code": None,
            "policy_version": None,
            "failure": "generation_settlement_unavailable",
        }
    )
    _entry_matches(recovered, unavailable)
    with pytest.raises(PackError, match="recovered"):
        _entry_matches(recovered, unavailable.model_copy(update={"request_bytes": 1}))
    coverage = [
        {"profile": "medium", "planned": 24, "completed": 1},
        {"profile": "high", "planned": 24, "completed": None},
    ]
    files = figures((result,), [], coverage)
    assert files == figures((result,), [], coverage)
    for path, raw in files.items():
        if path.endswith(".svg"):
            ElementTree.fromstring(raw)
    rendered = ElementTree.fromstring(files["figures/01-matched-effort.svg"])
    titles = [t.text for t in rendered.findall(".//{http://www.w3.org/2000/svg}title")]
    rows = list(csv.DictReader(io.StringIO(files["figure_data/01-matched-effort.csv"].decode())))
    assert rows[0]["value"] == str(result.episode.logical_actions)
    assert any(title.startswith(f"control {rows[0]['value']}") for title in titles)
    assert b"not run" in files["figures/10-study-coverage.svg"]
    (tmp_path / "digest-test").write_bytes(b"expected")
    _compare(tmp_path, {"digest-test": b"expected"})
    with pytest.raises(PackError, match="did not reproduce"):
        _compare(tmp_path, {"digest-test": b"tampered"})
