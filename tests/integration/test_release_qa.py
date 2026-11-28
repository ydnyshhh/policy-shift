import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from policyshift.cli import app
from policyshift.core import canonical_json, sha256_json
from policyshift.dashboard import DashboardIndex, SampleDetail
from policyshift.dataset import (
    InitialConfig,
    PackError,
    Selection,
    build_dataset,
    build_initial_pack,
    verify_dataset,
    write_dataset,
)
from policyshift.experiments.__main__ import app as pilot_app
from policyshift.experiments.baseline import BaselineRun, public_turn
from policyshift.experiments.protocol import FrozenPilot
from policyshift.qa import inspect_qa, run_qa, task_manifests
from policyshift.qa_archive import make_archive, verify_archive
from policyshift.qa_models import GATES, Receipt
from policyshift.review import ReviewRecord, load_selection, verify_reviewer_bundle
from policyshift.reviewer.bundle import (
    load_evidence,
    prepare_records,
    read_records,
    verify_release,
    write_release,
)
from policyshift.reviewer.lifecycle import Assessment, Ratings, review_status
from policyshift.runtime import Observation
from policyshift.workflow_runtime import WorkflowEpisode, WorkflowObservation

CONFIG = Path(__file__).resolve().parents[2] / "configs" / "generation" / "initial-v1.json"
PILOT = CONFIG.parents[1] / "experiments" / "pilot-v1.json"


@pytest.fixture(scope="module")
def artifacts(tmp_path_factory):
    root = tmp_path_factory.mktemp("releaseqa")
    dataset = root / "dataset"
    write_dataset(
        build_initial_pack(InitialConfig.model_validate_json(CONFIG.read_bytes())), dataset
    )
    runner = CliRunner()
    for args in (
        ["qa", "run", "--dataset", str(dataset), "--output", str(root / "qa")],
        ["review", "prepare", "--dataset", str(dataset), "--output", str(root / "records")],
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, (result.output, result.exception)
    return root


def export(artifacts, output, *, qa=None, reviews=None, draft=True):
    args = [
        "export",
        "reviewer",
        "--dataset",
        str(artifacts / "dataset"),
        "--qa",
        str(qa or artifacts / "qa"),
        "--reviews",
        str(reviews or artifacts / "records"),
        "--output",
        str(output),
    ]
    return CliRunner().invoke(app, [*args, "--draft"] if draft else args)


def test_gates_have_actual_receipts_and_hash_bound_evidence(artifacts):
    root = artifacts / "qa"
    verified = CliRunner().invoke(
        app, ["dataset", "verify", "--dataset", str(artifacts / "dataset"), "--qa", str(root)]
    )
    assert verified.exit_code == 0, verified.output
    summary = json.loads((root / "qa_summary.json").read_bytes())
    assert summary["receipt_count"] == 312 and summary["review_status"] == "review_pending"
    assert all(item["counts"]["passed"] == 24 for item in summary["gates"])
    for path in (root / "tasks").glob("*/receipts.jsonl"):
        receipts = [Receipt.model_validate_json(line) for line in path.read_bytes().splitlines()]
        assert tuple(row.check_id for row in receipts) == GATES
        assert all(row.status == "passed" and row.expected == row.actual for row in receipts)
        for row in receipts:
            assert (
                sha256((root / row.evidence_path).read_bytes()).hexdigest() == row.evidence_sha256
            )
        negative = receipts[4].actual
        assert negative["blocked_then_completed"] == [True, 1, 0, 1, 0]
        assert negative["prohibited_artifact_detected"] is True
        assert negative["mutated_artifact"] == [False, None, None, None, None]


@pytest.fixture(scope="module")
def q14_evidence(artifacts):
    return load_evidence(artifacts / "dataset", artifacts / "qa", load_selection(None))


def synthetic_assessment(**changes):
    return Assessment(
        **{
            "reviewer_id": "synthetic_test_reviewer",
            "reviewed_at": datetime(2000, 1, 1, tzinfo=UTC),
            "ratings": Ratings(**dict.fromkeys(Ratings.model_fields, 4)),
            "notes": "Synthetic QA fixture for the approval branch.",
            "critical_failure": False,
            "decision": "accepted",
            **changes,
        }
    )


def synthetic_assessments(evidence, directory):
    prepare_records(evidence, directory)
    accepted = synthetic_assessment().model_dump(mode="json")
    for path in directory.glob("*.json"):
        record = json.loads(path.read_bytes())
        assert record["assessment"] is None
        record["assessment"] = accepted
        path.write_bytes(canonical_json(record))


def test_q14_pending_path_and_reproducible_pinned_bundle(q14_evidence, tmp_path):
    reviews = tmp_path / "pending"
    prepare_records(q14_evidence, reviews)
    assert len(read_records(q14_evidence, reviews)) == 12
    with pytest.raises(PackError, match="12 Q14 record.*review_pending"):
        write_release(q14_evidence, reviews, tmp_path / "denied", approved=True)
    assert not (tmp_path / "denied").exists()
    left, right = tmp_path / "left", tmp_path / "right"
    manifest, digest = write_release(q14_evidence, reviews, left)
    assert write_release(q14_evidence, reviews, right) == (manifest, digest)
    assert verify_release(q14_evidence, left, digest) == (manifest, digest)
    assert (left / "reviewer.zip").read_bytes() == (right / "reviewer.zip").read_bytes()
    assert manifest.draft and manifest.automated_status == "passed"
    assert {task.status for task in manifest.tasks} == {"review_pending"}
    assert all(
        row["assessment"] is None
        for row in (json.loads(path.read_bytes()) for path in (left / "reviews").glob("*.json"))
    )
    with pytest.raises(PackError, match="expected SHA-256"):
        verify_release(q14_evidence, left, "0" * 64)


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"decision": "rejected"}, "rejected"),
        ({"decision": "revision_required"}, "revision_required"),
        ({"critical_failure": True}, "revision_required"),
        ({"ratings": {"correctness": 3}}, "revision_required"),
        ({"ratings": {"metadata": 3}}, "revision_required"),
        ({"binding": {"task_sha256": "0" * 64}}, "stale"),
        ({"binding": {"pack_sha256": "0" * 64}}, "stale"),
        ({"binding": {"evaluator_sha256": "0" * 64}}, "stale"),
        ({"binding": {"rubric_sha256": "0" * 64}}, "stale"),
        ({"binding": {"evidence_sha256": "0" * 64}}, "stale"),
    ],
)
def test_q14_review_blockers_are_retained_in_draft(q14_evidence, tmp_path, change, status):
    reviews = tmp_path / "records"
    synthetic_assessments(q14_evidence, reviews)
    task_id = q14_evidence.bindings[0].task_id
    path = reviews / f"{task_id}.json"
    record = json.loads(path.read_bytes())
    if "binding" in change:
        record["binding"].update(change["binding"])
    elif "ratings" in change:
        record["assessment"]["ratings"].update(change["ratings"])
    else:
        record["assessment"].update(change)
    path.write_bytes(canonical_json(record))
    with pytest.raises(PackError, match=f"1 Q14 record.*{status}"):
        write_release(q14_evidence, reviews, tmp_path / "denied", approved=True)
    draft = tmp_path / "draft"
    manifest, digest = write_release(q14_evidence, reviews, draft)
    assert verify_release(q14_evidence, draft, digest) == (manifest, digest)
    assert not (tmp_path / "denied").exists()
    assert manifest.tasks[0].status == status
    assert all(row.status == "accepted" for row in manifest.tasks[1:])


def test_q14_approved_export_with_synthetic_reviews(q14_evidence, tmp_path):
    reviews = tmp_path / "synthetic"
    synthetic_assessments(q14_evidence, reviews)
    output = tmp_path / "approved"
    manifest, digest = write_release(q14_evidence, reviews, output, approved=True)
    assert verify_release(q14_evidence, output, digest) == (manifest, digest)
    assert not manifest.draft and len(manifest.tasks) == 12
    assert all(task.status == "accepted" for task in manifest.tasks)
    current = q14_evidence.bindings[0]
    updated_evidence = replace(
        q14_evidence,
        bindings=(
            current.model_copy(update={"evaluator_sha256": "0" * 64}),
            *q14_evidence.bindings[1:],
        ),
    )
    with pytest.raises(PackError, match="stale"):
        verify_release(updated_evidence, output)


@pytest.mark.parametrize(
    "change",
    [
        {"reviewer_id": " "},
        {"reviewed_at": "2000-01-01T00:00:00"},
        {"notes": "  "},
        {"ratings": {"realism": True}},
        {"ratings": {"realism": 6}},
        {"decision": "approved"},
    ],
)
def test_q14_assessment_requires_strict_reviewer_inputs(change):
    data = synthetic_assessment().model_dump(mode="json")
    if "ratings" in change:
        data["ratings"].update(change["ratings"])
    else:
        data.update(change)
    with pytest.raises(ValidationError):
        Assessment.model_validate_json(canonical_json(data))


def test_q14_critical_rating_blocks_even_above_weighted_minimum(q14_evidence):
    binding = q14_evidence.bindings[0]
    ratings = Ratings(**(dict.fromkeys(Ratings.model_fields, 5) | {"verifier": 3}))
    record = q14_evidence.pending()[binding.task_id].model_copy(
        update={"assessment": synthetic_assessment(ratings=ratings)}
    )
    assert review_status(binding, record) == "revision_required"


def test_q14_self_consistent_modified_archive_fails_against_evidence(q14_evidence, tmp_path):
    reviews = tmp_path / "pending"
    output = tmp_path / "reviewer"
    prepare_records(q14_evidence, reviews)
    write_release(q14_evidence, reviews, output)
    manifest_path = output / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    target = next(item for item in manifest["artifacts"] if item["path"].startswith("tasks/"))
    tampered = (output / target["path"]).read_bytes() + b" "
    (output / target["path"]).write_bytes(tampered)
    target.update(sha256=sha256(tampered).hexdigest(), size_bytes=len(tampered))
    manifest_path.write_bytes(canonical_json(manifest) + b"\n")
    (output / "reviewer.zip").write_bytes(
        make_archive(
            {
                path.relative_to(output).as_posix(): path.read_bytes()
                for path in output.rglob("*")
                if path.is_file() and path.name != "reviewer.zip"
            }
        )
    )
    with pytest.raises(PackError, match="disagrees with verified evidence"):
        verify_release(q14_evidence, output)


def test_q14_missing_automated_gate_blocks_release(artifacts, tmp_path):
    qa = tmp_path / "qa"
    shutil.copytree(artifacts / "qa", qa)
    path = next((qa / "tasks").glob("*/receipts.jsonl"))
    rows = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(rows[1:]))
    with pytest.raises(PackError, match="all automated gates"):
        load_evidence(artifacts / "dataset", qa, load_selection(None))


def test_curated_export_is_deterministic_verified_and_pending(artifacts, tmp_path):
    left = tmp_path / "review-left"
    right = tmp_path / "review-right"
    denied = export(artifacts, left, draft=False)
    assert denied.exit_code != 0 and not left.exists()
    for output in (left, right):
        actual = export(artifacts, output)
        assert actual.exit_code == 0, (actual.output, actual.exception)
    index = verify_reviewer_bundle(left)
    assert index.draft and index.review_status == "review_pending" and len(index.tasks) == 12
    assert {task.scenario for task in index.tasks} == {
        "department_report",
        "change_request",
        "field_minimisation",
        "scope_revision",
    }
    assert (left / "reviewer.zip").read_bytes() == (right / "reviewer.zip").read_bytes()
    for entry in index.tasks:
        manual = ReviewRecord.model_validate_json((left / entry.review).read_bytes())
        assert manual.review_status == "review_pending" and manual.ratings is None
        assert manual.reviewer_id is None and manual.reviewed_at is None and manual.decision is None
        assert manual.task_sha256 == entry.task_sha256
        trace = (left / entry.trace).read_bytes()
        assert b'"trajectory_source":"reference"' in trace
        assert all(
            marker not in trace
            for marker in (b"raw_json", b"reference_policy", b"final_state_hash", b"facts")
        )
    with ZipFile(left / "reviewer.zip") as archive:
        assert set(archive.namelist()) == {
            "index.json",
            "SHA256SUMS",
            *(row.path for row in index.artifacts),
        }
        assert all(
            not name.startswith(("agent/", "trusted/", "reference/")) for name in archive.namelist()
        )
    dashboard = tmp_path / "dashboard-data"
    projected = CliRunner().invoke(
        app, ["export", "dashboard", "--reviewer", str(left), "--output", str(dashboard)]
    )
    assert projected.exit_code == 0, projected.output
    data = DashboardIndex.model_validate_json((dashboard / "index.json").read_bytes())
    assert data.qa.review_status == "review_pending" and data.qa.counts["passed"] == 312
    assert len(data.samples) == 12 and data.generated_at is None
    pairs = {pair.pair_id: pair for pair in data.pairs}
    assert len(pairs) == 4
    expected = {"index.json", data.bundle.path}
    for sample in data.samples:
        detail = SampleDetail.model_validate_json((dashboard / sample.detail_path).read_bytes())
        assert detail.reference.trajectory_source == "reference"
        assert detail.review.review_status == "review_pending"
        pair = pairs[sample.pair_id]
        assert set(pair.task_ids) == {"control", "restricted", "restored"}
        assert pair.task_ids[sample.variant] == sample.task_id
        assert pair.records_sha256 == sha256_json(list(detail.task.records))
        expected.add(sample.detail_path)
        for download in detail.downloads:
            assert sha256((dashboard / download.path).read_bytes()).hexdigest() == download.sha256
            expected.add(download.path)
    actual = {
        file.relative_to(dashboard).as_posix() for file in dashboard.rglob("*") if file.is_file()
    }
    assert actual == expected
    (left / "reviewer.zip").write_bytes(b"broken archive")
    failed = CliRunner().invoke(app, ["export", "verify-reviewer", "--bundle", str(left)])
    assert failed.exit_code == 1 and json.loads(failed.stdout)["status"] == "invalid"


def test_missing_receipt_is_not_run_and_blocks_curated_export(artifacts, tmp_path):
    qa = tmp_path / "qa-copy"
    shutil.copytree(artifacts / "qa", qa)
    path = next((qa / "tasks").glob("*/receipts.jsonl"))
    path.write_bytes(b"\n".join(path.read_bytes().splitlines()[1:]) + b"\n")
    result = CliRunner().invoke(
        app, ["dataset", "verify", "--dataset", str(artifacts / "dataset"), "--qa", str(qa)]
    )
    assert result.exit_code == 1
    assert json.loads(result.stdout)["qa_counts"]["not_run"] == 1
    output = tmp_path / "draft"
    assert export(artifacts, output, qa=qa).exit_code == 1 and not output.exists()


def test_stale_pending_record_blocks_draft_without_claiming_a_review(artifacts, tmp_path):
    reviews = tmp_path / "reviews-copy"
    shutil.copytree(artifacts / "records", reviews)
    file = next((reviews / "records").glob("*.json"))
    record = json.loads(file.read_bytes())
    record["task_sha256"] = "0" * 64
    file.write_bytes(canonical_json(record))
    output = tmp_path / "draft"
    result = export(artifacts, output, reviews=reviews)
    assert result.exit_code == 1 and "stale" in json.loads(result.stdout)["reason"]
    assert not output.exists()


def test_invalid_dataset_records_blocked_and_not_run_gates(tmp_path):
    source = tmp_path / "skeleton"
    write_dataset(build_dataset(Selection()), source)
    (source / "agent" / "extra.json").write_bytes(b"{}")
    output = tmp_path / "qa"
    result = run_qa(source, output)
    assert result.automated_status == "blocked" and result.counts["invalid"] == 1
    assert result.counts["not_run"] == 12 and result.counts["passed"] == 0
    assert (output / "pack-receipts.jsonl").is_file()


def test_bad_reference_keeps_invalid_and_dependent_not_run_receipts(tmp_path, monkeypatch):
    import policyshift.qa as runner

    source = tmp_path / "skeleton"
    write_dataset(build_dataset(Selection()), source)
    original = runner.write_reference_pack

    def inject_corrupt_fixture(output, specs, **kwargs):
        written = original(output, specs, **kwargs)
        (output / "control" / "reference.jsonl").write_bytes(b"invalid trace\n")
        return written

    monkeypatch.setattr(runner, "write_reference_pack", inject_corrupt_fixture)
    output = tmp_path / "qa"
    result = run_qa(source, output)
    assert result.automated_status == "blocked" and result.counts["invalid"] == 2
    assert result.counts["not_run"] == 5


def test_archive_rejects_unlisted_paths_before_extraction(tmp_path):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("../outside.txt", "excluded")
    with pytest.raises(PackError, match="allowlist"):
        verify_archive(stream.getvalue(), {"index.json": b"{}"}, tmp_path)
    assert not (tmp_path / "outside.txt").exists()


def test_a_failed_measurement_stays_failed_after_verification(tmp_path, monkeypatch):
    import policyshift.qa as runner

    source = tmp_path / "skeleton"
    pack = build_dataset(Selection())
    write_dataset(pack, source)
    original = runner.policy_boundary

    def adverse_fixture(spec):
        actual = original(spec)
        return {**actual, "denied_applied": 1} if spec.variant == "restricted" else actual

    monkeypatch.setattr(runner, "policy_boundary", adverse_fixture)
    root = tmp_path / "qa"
    summary = run_qa(source, root)
    verified, _ = inspect_qa(pack, root)
    assert summary == verified and verified.automated_status == "blocked"
    assert verified.counts["failed"] == 1 and verified.counts["invalid"] == 0


def test_pilot_freeze_is_repeatable_and_rejects_edits(artifacts, tmp_path):
    runner = CliRunner()
    common = [
        "--config",
        str(PILOT),
        "--dataset",
        str(artifacts / "dataset"),
        "--qa",
        str(artifacts / "qa"),
        "--source-commit",
        "1" * 40,
    ]
    frozen, repeated = tmp_path / "frozen", tmp_path / "repeated"
    for dest in (frozen, repeated):
        result = runner.invoke(pilot_app, ["plan", *common, "--output", str(dest)])
        assert result.exit_code == 0, result.output
    raw = (frozen / "pilot.json").read_bytes()
    assert (repeated / "pilot.json").read_bytes() == raw
    assert (repeated / "SHA256SUMS").read_bytes() == (frozen / "SHA256SUMS").read_bytes()
    plan = FrozenPilot.model_validate_json(raw)
    assert plan.model_status == "not_run" and plan.review_status == "review_pending"
    assert plan.model_bindings is None and plan.pricing_snapshot is None
    assert plan.approved_spend_usd_micros == 0
    assert len(plan.tasks) == 24 and len({task.pair_id for task in plan.tasks}) == 8
    assert len(plan.assignments) == len({row.assignment_id for row in plan.assignments}) == 216
    target = {
        task.task_id for task in plan.tasks if task.selection.scenario == "field_minimisation"
    }
    smoke = [row for row in plan.assignments if row.phase == "smoke"]
    assert len(smoke) == 3 and {row.task_id for row in smoke} == target
    assert all(row.model_slot == row.repetition == 1 for row in smoke)
    for task in plan.tasks:
        assert {
            (row.model_slot, row.repetition)
            for row in plan.assignments
            if row.task_id == task.task_id
        } == {(slot, rep) for slot in range(1, 4) for rep in range(1, 4)}
    args = ["verify-plan", *common, "--plan", str(frozen)]
    result = runner.invoke(pilot_app, args)
    assert result.exit_code == 0, result.output
    assert runner.invoke(pilot_app, ["plan", *common, "--output", str(frozen)]).exit_code == 1
    assert (frozen / "pilot.json").read_bytes() == raw
    tampered = raw.replace(b'"provider_retries":0', b'"provider_retries":1')
    (frozen / "pilot.json").write_bytes(tampered)
    (frozen / "SHA256SUMS").write_text(
        f"{sha256(tampered).hexdigest()}  pilot.json\n", encoding="ascii"
    )
    result = runner.invoke(pilot_app, args)
    assert result.exit_code == 1 and "disagree" in result.output


def test_scripted_run_uses_public_turns_and_replays_valid_outcomes(artifacts, tmp_path):
    dataset = artifacts / "dataset"
    baselines = tmp_path / "baselines"
    runner = CliRunner()
    result = runner.invoke(
        pilot_app, ["baseline", "--dataset", str(dataset), "--output", str(baselines)]
    )
    assert result.exit_code == 0, result.output
    args = ["verify-baseline", "--dataset", str(dataset), "--run", str(baselines)]
    checked = runner.invoke(pilot_app, args)
    assert checked.exit_code == 0, checked.output
    assert (
        json.loads(result.stdout)
        == json.loads(checked.stdout)
        == {
            "trajectory_source": "scripted_baseline",
            "episodes": 25,
            "score_valid": 25,
            "full_reward": 24,
            "stopped": 1,
        }
    )
    run = BaselineRun.model_validate_json((baselines / "baselines.json").read_bytes())
    assert [entry.evaluation.reward for entry in run.episodes if entry.mode == "stop"] == [0]
    pack = verify_dataset(dataset)
    for task in task_manifests(pack):
        raw = pack.files[task.initial_observation]
        schema = Observation if task.tool_schema_version == "1.0" else WorkflowObservation
        turn = public_turn(schema.model_validate_json(raw))
        assert set(turn.model_dump()) == {"instruction", "observation", "action_schema"}
        assert canonical_json(turn.action_schema) + b"\n" == pack.files[task.action_schema]
        evidence = turn.model_dump_json()
        assert all(
            marker not in evidence for marker in ("expected_rows", "review-open", "scope-update")
        )
    restricted = next(
        spec
        for spec in pack.specs
        if spec.base.scenario == "partial_cancellation" and spec.variant == "restricted"
    )
    saved = baselines / f"complete-{restricted.task_id}.json"
    episode = WorkflowEpisode.model_validate_json(saved.read_bytes())
    assert len([row for row in episode.trace if row.kind == "policy_event"]) == 2
    assert [row.item_id for row in episode.final_state.workspace.draft] == ["catalog"]
    wrong = artifacts / "qa" / "evidence" / restricted.task_id / "Q05.json"
    observed = json.loads(wrong.read_bytes())["actual"]
    assert observed["wrong_value_code"] == "INVALID_ARGUMENT"
    assert observed["wrong_value_score"] == [True, 0, 1, 1, 0]
    saved.write_bytes(saved.read_bytes().replace(b'"scripted_baseline"', b'"reference"', 1))
    assert runner.invoke(pilot_app, args).exit_code == 1
