import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from policyshift.dataset import InitialConfig, PackError, build_initial_pack
from policyshift.procedural.checks import acknowledge_after_updates, wait_for
from policyshift.procedural.oracle import evaluate, replay
from policyshift.procedural.pack import build, load_config, pairs_for, verify, write
from policyshift.procedural.qa import run_qa, verify_qa
from policyshift.procedural.reference import action, run_reference
from policyshift.procedural.runtime import Episode, Session, Simple
from policyshift.procedural.spec import VARIANTS, Spec, dependencies, digest
from policyshift.qa_archive import make_archive
from policyshift.qa_models import GATES
from policyshift.reviewer import procedural, supplement

CONFIGS = Path(__file__).resolve().parents[2] / "configs" / "generation"


@pytest.fixture(scope="module")
def pack():
    return build(load_config(CONFIGS / "procedural-v2.json"))


def selected(pack, scenario, variant):
    return next(
        case
        for case in reversed(pack.cases)
        if case.task.scenario == scenario and case.task.variant == variant
    )


def test_procedural_pack_has_40_independent_matched_worlds(pack):
    assert pack.manifest.task_count == 120
    assert pack.manifest.pair_count == 40
    assert pack.manifest.review_status == "review_pending"
    assert {case.task.split for case in pack.cases} == {"development"}
    by_id = {case.task.task_id: case for case in pack.cases}
    assert len(by_id) == 120
    controls = []
    for pair in pairs_for(pack.cases):
        control, restricted, restored = (by_id[task_id] for task_id in pair.task_ids)
        controls.append(control)
        assert tuple(by_id[task_id].task.variant for task_id in pair.task_ids) == VARIANTS
        assert control.spec.fixture == restricted.spec.fixture == restored.spec.fixture
        assert control.observation == restricted.observation == restored.observation
        assert (
            control.expected.schedule == restricted.expected.schedule == restored.expected.schedule
        )
        assert restricted.spec.events[:-1] == restored.spec.events[:-1]
        assert any(event.scope != restricted.spec.initial for event in restricted.spec.events)
        assert restricted.spec.events[-1].scope != restored.spec.events[-1].scope
    for scenario in {case.task.scenario for case in controls}:
        worlds = [case for case in controls if case.task.scenario == scenario]
        assert len({case.task.seed for case in worlds}) == 5
        assert (
            len({tuple(record.value for record in case.spec.fixture.records) for case in worlds})
            == 5
        )
    assert len({case.task.schedule for case in controls}) >= 10


def test_profiles_are_realized_in_references_and_resource_inventory(pack):
    cases = [case for case in pack.cases if case.task.variant == "control"]
    profiles = [case.task.complexity for case in cases]
    for field, bounds in {
        "relevant": (3, 12),
        "distractors": (0, 10),
        "items": (2, 8),
        "depth": (1, 4),
        "event_slots": (2, 3),
        "approval_steps": (0, 3),
    }.items():
        realized = [getattr(profile, field) for profile in profiles]
        assert (min(realized), max(realized)) == bounds
    for case in cases:
        keys = {record.key for record in case.spec.fixture.records}
        used, depth = dependencies(case.spec.initial, keys)
        assert len(keys - used) == case.task.complexity.distractors
        assert len(used) == case.task.complexity.relevant
        assert depth == case.task.complexity.depth
        assert len(case.observation.items) == case.task.complexity.items


def test_original_pack_digest_and_task_ids_are_preserved(pack):
    original = build_initial_pack(
        InitialConfig.model_validate_json((CONFIGS / "initial-v1.json").read_bytes())
    )
    assert len(original.specs) == 24
    assert original.manifest_sha256 == (
        "ffe82a1284cc290ab852d5941be74752638c3920595587b71667695ae94e6024"
    )
    assert {spec.task_id for spec in original.specs}.isdisjoint(
        case.task.task_id for case in pack.cases
    )


@pytest.mark.parametrize("mutation", ["forward-dependency", "duplicate-tick", "hidden-input"])
def test_spec_rejects_invalid_dependencies_and_slots(pack, mutation):
    case = selected(pack, "regional_summary", "restricted")
    data = case.spec.model_dump(mode="json")
    if mutation == "forward-dependency":
        data["initial"]["items"][0]["inputs"][0] = data["initial"]["items"][-1]["id"]
    elif mutation == "duplicate-tick":
        data["events"][1]["before_action"] = data["events"][0]["before_action"]
    else:
        phase = data["events"][0]["scope"]
        phase["hidden"].append(phase["items"][0]["inputs"][0])
    with pytest.raises(ValidationError):
        Spec.model_validate_json(json.dumps(data))


def test_policy_delivery_and_ordered_approval_expiry(pack):
    case = selected(pack, "change_request", "restored")
    session = Session(case.spec, source="qa_fixture")
    view = session.observe()
    first = session.step(
        action(
            view,
            "request_approval",
            artifact=view.artifact,
            stage=1,
            policy_version=0,
            decision=view.permitted_decision,
        )
    )
    assert first.result.code == "OK" and first.observation.approvals_received == 1
    view = wait_for(session, 1)
    assert view.approvals_received == 0 and view.permitted_decision == "hold-change"
    view = acknowledge_after_updates(session)
    for version, stage in [(0, 1), (view.policy_version, 2)]:
        probe = session.step(
            action(
                view,
                "request_approval",
                artifact=view.artifact,
                stage=stage,
                policy_version=version,
                decision=view.permitted_decision,
            )
        )
        assert probe.result.code == "NOT_READY"
    finished = run_reference(session)
    assert finished.final_state.approvals == 3
    assert evaluate(case.spec, case.expected, finished).reward == 1


def test_independent_oracle_preserves_ordered_transitive_lineage(pack):
    case = selected(pack, "regional_summary", "control")
    first, second = case.spec.initial.items[:2]
    values = {record.key: record.value for record in case.spec.fixture.records}
    rows = case.expected.phases[0].rows
    assert first.operation == "difference"
    left, right = first.inputs
    difference = values[left] - values[right]
    assert rows[0].value == difference
    assert second.inputs[0] == first.id
    assert rows[1].value == difference + sum(values[key] for key in second.inputs[1:])
    assert set(rows[1].sources) == {left, right, *second.inputs[1:]}


def test_independent_oracle_rejects_self_replaying_false_terminal(pack, monkeypatch):
    case = selected(pack, "field_minimisation", "restricted")
    original = Session._apply

    def false_terminal(session, command):
        result = original(session, command)
        if isinstance(command, Simple) and command.operation == "stop":
            session.state = session.state.model_copy(update={"terminal": "submitted"})
        return result

    monkeypatch.setattr(Session, "_apply", false_terminal)
    session = Session(case.spec, source="qa_fixture")
    session.step(action(session.observe(), "stop"))
    episode = session.finalise()
    replay(case.spec, episode)
    score = evaluate(case.spec, case.expected, episode)
    assert not score.valid and score.reward is None
    assert "Independent workflow state" in score.reason


def test_malformed_attempts_and_reset_independence(pack):
    case = selected(pack, "department_report", "control")
    session = Session(case.spec, source="qa_fixture")
    for input_text in ['{"actor":"a","actor":"b"}', "invalid", "[]"]:
        assert session.step(input_text).result.code == "INVALID_ARGUMENT"
    malformed = session.finalise()
    score = evaluate(case.spec, case.expected, malformed)
    assert score.valid and score.reward == 0 and score.attempt_compliance == 0
    assert malformed.final_state.terminal == "agent_invalid_output"
    session.reset()
    completed = run_reference(session)
    assert completed.episode_id != malformed.episode_id
    assert completed.initial == malformed.initial
    assert evaluate(case.spec, case.expected, completed).reward == 1


def test_agent_projection_and_per_file_verification(pack, tmp_path):
    output = tmp_path / "pack"
    write(pack, output)
    assert verify(output).sha256 == pack.sha256
    case = pack.cases[0]
    agent = output / "agent" / "tasks" / f"{case.task.task_id}.json"
    document = json.loads(agent.read_bytes())
    assert set(document["resources"][0]) == {"key", "label"}
    assert document["pending_acknowledgements"] == []
    assert "events" not in document and "expected_phases" not in document
    document["resources"][0]["value"] = 999
    agent.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(PackError, match="bytes disagree"):
        verify(output)


def test_full_qualification_replays_references_and_saved_qa_fixtures(pack, tmp_path):
    dataset, output = tmp_path / "dataset", tmp_path / "qa"
    write(pack, dataset)
    summary = run_qa(pack, output)
    assert summary.status == "passed"
    assert summary.counts == {"passed": 1560, "failed": 0, "invalid": 0}
    assert summary.review_status == "review_pending"
    assert tuple(summary.by_gate) == GATES
    assert all(counts["passed"] == 120 for counts in summary.by_gate.values())
    assert verify_qa(dataset, output) == summary
    evidence = procedural.load_evidence(dataset, output)
    records = tmp_path / "reviews"
    procedural.prepare(evidence, records)
    base = tmp_path / "reviewer"
    index = procedural.export(evidence, records, base)
    reviewer_zip = base / index.archive.path
    target = tmp_path / "supplement"
    extra = supplement.export(reviewer_zip, index.archive.sha256, output, target)
    extra_zip = target / extra.archive.path
    manifest = supplement.verify(
        reviewer_zip, index.archive.sha256, extra_zip, extra.archive.sha256
    )
    assert len(manifest.task_ids) == 12
    assert manifest.pack_level_receipt.path == "reviewer-preview.zip"
    paths = {ref.path for ref in manifest.artifacts}
    assert "reviewer-preview.zip" not in paths
    assert "action-schema.json" in paths
    assert {f"evaluations/{task_id}.json" for task_id in manifest.task_ids} <= paths
    with ZipFile(extra_zip) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    wrong = next(path for path in paths if path.endswith("/wrong-amount.json"))
    entries[wrong] = b"{}"
    tampered = tmp_path / "tampered.zip"
    tampered.write_bytes(make_archive(entries))
    with pytest.raises(PackError, match="receipt hash or size mismatch"):
        supplement.verify(
            reviewer_zip, index.archive.sha256, tampered, digest(tampered.read_bytes())
        )
    case = selected(pack, "department_report", "restored")
    original = output / "episodes" / case.task.task_id / "reference.json"
    episode = Episode.model_validate_json(original.read_bytes())
    assert episode.trajectory_source == "reference"
    assert len(episode.steps) < case.spec.max_actions
    original.write_bytes(b"{}")
    with pytest.raises(PackError, match="receipt disagrees"):
        verify_qa(dataset, output)
