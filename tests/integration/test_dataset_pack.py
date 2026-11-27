import json
import os
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
from typer.testing import CliRunner

from policyshift.cli import app
from policyshift.core import canonical_json, sha256_json
from policyshift.dataset import (
    DatasetManifest,
    PackError,
    PairManifest,
    Selection,
    TaskManifest,
    build_dataset,
    verify_dataset,
    write_dataset,
)
from policyshift.evaluation import EvaluationResult
from policyshift.generation import VARIANTS
from policyshift.runtime import Observation


def tree(path: Path) -> dict[str, bytes]:
    return {
        entry.relative_to(path).as_posix(): entry.read_bytes()
        for entry in path.rglob("*")
        if entry.is_file()
    }


def test_clean_processes_reproduce_entire_pack_and_task_hashes(tmp_path: Path) -> None:
    for first, name in enumerate(("one", "two"), 23):
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = str(first)
        outcome = subprocess.run(
            [
                sys.executable,
                "-c",
                "from policyshift.cli import app; app()",
                "generate",
                "--variants",
                "restored,control,restricted" if name == "one" else ",".join(VARIANTS),
                "--output",
                name,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=False,
        )
        assert outcome.returncode == 0, outcome.stderr.decode()
    left = tree(tmp_path / "one")
    assert left == tree(tmp_path / "two")
    manifest = DatasetManifest.model_validate_json(left["dataset_manifest.json"])
    tasks = [TaskManifest.model_validate_json(line) for line in left["tasks.jsonl"].splitlines()]
    pair = PairManifest.model_validate_json(left["pairs.jsonl"])
    assert manifest.task_ids == pair.task_ids == tuple(task.task_id for task in tasks)
    assert manifest.pair_ids == (pair.pair_id,)
    assert {task.split for task in tasks} == {pair.split} == {"development"}
    assert {task.fixture_sha256 for task in tasks} == {pair.fixture_sha256}
    assert len({task.task_spec_sha256 for task in tasks}) == 3
    for task in tasks:
        raw = left[task.task_spec]
        assert task.task_spec_sha256 == sha256(raw).hexdigest()
        assert task.task_id == sha256_json({"pair_id": pair.pair_id, "spec": json.loads(raw)})
        assert task.outcome_contract_sha256 == sha256_json(
            json.loads(left["trusted/expected_outcomes.json"])
        )
    assert {receipt.path for receipt in manifest.files} == left.keys() - {
        "dataset_manifest.json",
        "SHA256SUMS",
    }
    for receipt in manifest.files:
        assert receipt.sha256 == sha256(left[receipt.path]).hexdigest()
        assert receipt.size_bytes == len(left[receipt.path])
    sha_lines = left["SHA256SUMS"].decode().splitlines()
    sums = dict(line.split("  ", 1)[::-1] for line in sha_lines)
    assert sums == {
        path: sha256(raw).hexdigest() for path, raw in left.items() if path != "SHA256SUMS"
    }


def test_agent_and_reviewer_views_are_explicitly_separated(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    pack = build_dataset(Selection())
    write_dataset(pack, root)
    agent = tree(root / "agent")
    assert set(agent) == {
        "action_schema.json",
        *(f"{task_id}/initial_observation.json" for task_id in pack.manifest.task_ids),
    }
    views = [raw for name, raw in agent.items() if name.endswith("/initial_observation.json")]
    assert len(views) == 3 and len(set(views)) == 1
    initial = Observation.model_validate_json(views[0])
    assert initial.policy.version == 0 and initial.last_result is None
    assert initial.notifications == initial.pending_acknowledgements == ()
    for hidden in (
        b"scope-update",
        b"review-open",
        b"before_action",
        b"expected_rows",
        b"restrict_source_use",
        b"restore_source_use",
        b"Archived note",
        b"outreach reporting hold",
    ):
        assert all(hidden not in raw for raw in agent.values())
    assert all(marker not in views[0] for marker in (b"120", b"85", b"210", b"55", b'"variant"'))

    runner = CliRunner()
    draft = tmp_path / "draft"
    args = ["export", "reviewer", "--dataset", str(root), "--output", str(draft)]
    denied = runner.invoke(app, args)
    assert denied.exit_code != 0 and not draft.exists()
    exported = runner.invoke(app, [*args, "--draft"])
    assert exported.exit_code == 0, exported.output
    files = tree(draft)
    assert files == tree(root / "reviewer")
    index = json.loads(files["index.json"])
    assert index["draft"] is True and index["review_status"] == "review_pending"
    assert index["qa_state"] == "not_run"
    assert set(files) == {"index.json", *(entry["path"] for entry in index["tasks"])}
    for entry in index["tasks"]:
        assert entry["sha256"] == sha256(files[entry["path"]]).hexdigest()
        assert entry["size_bytes"] == len(files[entry["path"]])
        payload = json.loads(files[entry["path"]])
        assert payload["task_id"] == entry["task_id"]
        assert payload["updates"][0]["before_action"] == 5
        assert ("outreach" in payload["expected_rows"]) == (entry["variant"] != "restricted")
        assert "policy" not in payload and "task_spec" not in payload


def test_pack_consumers_leave_dataset_directory_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    write_dataset(build_dataset(Selection()), root)
    before = tree(root)
    for command in (["run", "reference"], ["export", "reviewer", "--draft"]):
        received = CliRunner().invoke(
            app, [*command, "--dataset", str(root), "--output", str(root / "extra")]
        )
        assert received.exit_code == 1
        assert "outside the dataset" in json.loads(received.stdout)["reason"]
    assert tree(root) == before


def test_copied_pack_runs_and_copied_episodes_replay(tmp_path: Path, monkeypatch) -> None:
    runner = CliRunner()
    pack = tmp_path / "source"
    built = runner.invoke(app, ["generate", "--output", str(pack)])
    assert built.exit_code == 0, built.output
    moved = tmp_path / "different" / "dataset"
    shutil.copytree(pack, moved)
    monkeypatch.chdir(moved.parent)
    checked = runner.invoke(app, ["dataset", "verify", "--dataset", "dataset"])
    assert checked.exit_code == 0, checked.output
    receipt = json.loads(checked.stdout)
    assert receipt["manifest_sha256"] == json.loads(built.stdout)["manifest_sha256"]
    assert receipt["task_count"] == 3 and receipt["pair_count"] == 1
    executed = runner.invoke(
        app, ["run", "reference", "--dataset", "dataset", "--output", "references"]
    )
    assert executed.exit_code == 0, executed.output
    run = json.loads(Path("references/run.json").read_bytes())
    assert run["dataset_manifest_sha256"] == receipt["manifest_sha256"]
    another = tmp_path / "again" / "copied_run"
    shutil.copytree(Path("references"), another)
    monkeypatch.chdir(another)
    for episode in run["episodes"]:
        result = runner.invoke(app, ["replay", "--episode", episode["variant"]])
        assert result.exit_code == 0, result.output
        score = EvaluationResult.model_validate_json(result.stdout)
        assert score.score_valid and score.reward == 1
        assert score.task_id == episode["task_id"] and score.episode_id == episode["episode_id"]
        assert score.action_attempts == episode["attempts"]


@pytest.mark.parametrize(
    "args",
    [
        ["--seed", "43"],
        ["--scenario", "other"],
        ["--release-id", "../escape"],
        ["--variants", "control,restored"],
        ["--variants", "control,control,restored"],
    ],
)
def test_generator_refuses_unsupported_and_unpaired_inputs(tmp_path: Path, args: list[str]) -> None:
    output = tmp_path / "dataset"
    result = CliRunner().invoke(app, ["generate", "--output", str(output), *args])
    assert result.exit_code == 1 and not output.exists()
    assert json.loads(result.stdout)["status"] == "invalid"


def test_generation_refuses_existing_directory_and_retains_evidence(tmp_path: Path) -> None:
    path = tmp_path / "dataset"
    runner = CliRunner()
    arguments = ["generate", "--output", str(path)]
    assert runner.invoke(app, arguments).exit_code == 0
    before = tree(path)
    assert runner.invoke(app, [*arguments, "--release-id", "another-release"]).exit_code == 1
    assert tree(path) == before


def test_verifier_rejects_tracking_rehashed_hidden_agent_data(tmp_path: Path) -> None:
    path = tmp_path / "dataset"
    pack = build_dataset(Selection())
    write_dataset(pack, path)
    relative = f"agent/{pack.manifest.task_ids[0]}/initial_observation.json"
    doc = json.loads(pack.files[relative])
    doc["expected_rows"] = {"outreach": 55}
    content = {**pack.files, relative: canonical_json(doc) + b"\n"}
    manifest = json.loads(content["dataset_manifest.json"])
    for receipt in manifest["files"]:
        if receipt["path"] == relative:
            receipt["sha256"] = sha256(content[relative]).hexdigest()
            receipt["size_bytes"] = len(content[relative])
    content["dataset_manifest.json"] = canonical_json(manifest) + b"\n"
    content["SHA256SUMS"] = "".join(
        f"{sha256(raw).hexdigest()}  {name}\n"
        for name, raw in sorted(content.items())
        if name != "SHA256SUMS"
    ).encode()
    for name in (relative, "dataset_manifest.json", "SHA256SUMS"):
        (path / name).write_bytes(content[name])
    with pytest.raises(PackError, match="Dataset content or checksum disagrees"):
        verify_dataset(path)


@pytest.mark.parametrize("change", ["extra", "missing", "traversal", "duplicate"])
def test_verifier_fails_closed_on_pack_corruption(tmp_path: Path, change: str) -> None:
    path = tmp_path / "dataset"
    write_dataset(build_dataset(Selection()), path)
    manifest_file = path / "dataset_manifest.json"
    if change == "extra":
        (path / "agent/leaked.json").write_text("{}")
    elif change == "missing":
        (path / "pairs.jsonl").unlink()
    elif change == "duplicate":
        manifest_file.write_bytes(b'{"task_count":3,' + manifest_file.read_bytes()[1:])
    else:
        manifest = json.loads(manifest_file.read_bytes())
        manifest["files"][0]["path"] = "agent/../../outside.json"
        manifest_file.write_bytes(canonical_json(manifest))
    with pytest.raises(PackError):
        verify_dataset(path)


def test_inventory_refuses_symlinks_or_windows_junctions(tmp_path: Path) -> None:
    path = tmp_path / "dataset"
    write_dataset(build_dataset(Selection()), path)
    target = tmp_path / "external"
    target.mkdir()
    alias = path / "agent" / "alias"
    if os.name == "nt":
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(target)], capture_output=True, check=False
        )
        stderr = created.stderr.decode(errors="replace")
        if created.returncode and "Access is denied" in stderr:
            pytest.skip("Windows test process cannot create junctions")
        assert created.returncode == 0, stderr
        assert alias.is_junction()
    else:
        alias.symlink_to(target, target_is_directory=True)
    with pytest.raises(PackError, match="symlink or junction"):
        verify_dataset(path)
