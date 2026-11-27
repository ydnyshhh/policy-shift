import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

from typer.testing import CliRunner

from policyshift.cli import app
from policyshift.dataset import Selection, TaskManifest, build_dataset, verify_dataset

CONFIG = Path(__file__).resolve().parents[2] / "configs" / "generation" / "initial-v1.json"


def test_m3_skeleton_digest_stays_compatible():
    assert build_dataset(Selection()).manifest_sha256 == (
        "24a383d4d0aefc65cfe07eb2b79d521d08088ba1192c18b3ca5685b7e51f76d6"
    )


def test_initial_pack_regenerates_and_all_saved_references_replay(tmp_path):
    original = tmp_path / "original"
    regenerated = tmp_path / "regenerated"
    for seed, output in ((17, original), (41, regenerated)):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from policyshift.cli import app; app()",
                "dataset",
                "build",
                "--config",
                str(CONFIG),
                "--output",
                str(output),
            ],
            cwd=tmp_path,
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr.decode()
    pack = verify_dataset(original)
    assert pack.files == verify_dataset(regenerated).files
    assert pack.manifest.family_counts == {
        family: 6
        for family in (
            "document_governance",
            "approval_workflows",
            "data_processing",
            "task_interruption",
        )
    }
    tasks = [
        TaskManifest.model_validate_json(line) for line in pack.files["tasks.jsonl"].splitlines()
    ]
    assert len({task.task_id for task in tasks}) == 24
    assert Counter(task.pair_id for task in tasks) == dict.fromkeys(pack.manifest.pair_ids, 3)
    assert len(pack.manifest.pair_ids) == 8
    profiles = [json.loads(line) for line in pack.files["difficulty.jsonl"].splitlines()]
    assert {profile["task_id"] for profile in profiles} == set(pack.manifest.task_ids)
    assert sorted({profile["serial_depth_to_submit"] for profile in profiles}) == [3, 4]
    for index in range(0, len(tasks), 3):
        shared = tasks[index : index + 3]
        assert len({task.fixture_sha256 for task in shared}) == 1
        views = [pack.files[task.initial_observation] for task in shared]
        assert len(set(views)) == 1
        assert all(
            marker not in views[0]
            for marker in (b"scope-update", b"review-open", b"expected_rows", b"facts")
        )

    run = tmp_path / "runs"
    reports = tmp_path / "results"
    runner = CliRunner()
    result = runner.invoke(
        app, ["run", "reference", "--dataset", str(regenerated), "--output", str(run)]
    )
    assert result.exit_code == 0, result.output
    run_manifest = json.loads((run / "run.json").read_bytes())
    assert all(len(episode["acknowledgement_lags"]) == 2 for episode in run_manifest["episodes"])
    scored = runner.invoke(
        app,
        [
            "run",
            "evaluate",
            "--dataset",
            str(regenerated),
            "--run",
            str(run),
            "--output",
            str(reports),
        ],
    )
    assert scored.exit_code == 0, scored.output
    scored_reports = [json.loads(path.read_bytes()) for path in reports.glob("*/*.json")]
    assert {report["task_id"] for report in scored_reports} == set(pack.manifest.task_ids)
    assert len(scored_reports) == 24 and all(report["reward"] == 1 for report in scored_reports)
    replay = runner.invoke(app, ["replay", "--episode", str(run / "scope_revision" / "restored")])
    assert replay.exit_code == 0 and json.loads(replay.stdout)["score_valid"] is True
