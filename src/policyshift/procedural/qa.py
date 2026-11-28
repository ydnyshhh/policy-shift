"""Run and retain Q01–Q13 evidence for the procedural development pack."""

import json
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from policyshift.core import Contract, sha256_json, unique_json_keys
from policyshift.dataset import (
    Digest,
    FileReceipt,
    PackError,
    _inventory,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
)
from policyshift.procedural.checks import (
    Checks,
    Fixtures,
    check_reference,
    isolation,
    matched,
    negative_controls,
    policy_boundary,
    reset_independence,
    unique_inventory,
)
from policyshift.procedural.oracle import Expected, Score, evaluate, replay
from policyshift.procedural.pack import (
    REVIEWER_FIELDS,
    Case,
    Pack,
    pairs_for,
    receipts,
    reviewer_content,
    verify,
)
from policyshift.procedural.reference import run_reference
from policyshift.procedural.runtime import Episode, Observation
from policyshift.procedural.spec import Spec, digest
from policyshift.qa_archive import make_archive, verify_archive
from policyshift.qa_models import GATES, Gate, source_revision

type CheckStatus = Literal["passed", "failed", "invalid"]


class Receipt(Contract):
    task_id: Digest
    spec_sha256: Digest
    pack_sha256: Digest
    check: Gate
    status: CheckStatus
    observations: Checks
    reason: str | None = None
    artifacts: tuple[FileReceipt, ...] = ()


class Summary(Contract):
    schema_version: Literal["2.0"] = "2.0"
    dataset_sha256: Digest
    qa_revision: Digest
    tasks: int
    pairs: int
    status: Literal["passed", "blocked"]
    review_status: Literal["review_pending"] = "review_pending"
    counts: dict[CheckStatus, int]
    by_gate: dict[Gate, dict[CheckStatus, int]]
    artifacts: tuple[FileReceipt, ...]


DIRECT_EVIDENCE: dict[Gate, tuple[str, ...]] = {
    "Q01": ("reference",),
    "Q02": ("reference",),
    "Q03": ("reference",),
    "Q04": ("reference", "alternative"),
    "Q05": ("abandonment", "wrong-amount", "denied-then-completed"),
    "Q06": ("policy-boundary",),
    "Q08": ("reset-reference",),
    "Q09": ("reference",),
}


def _qa_revision() -> str:
    return sha256_json(
        {
            "legacy": source_revision(),
            "package": {
                path.name: digest(path.read_bytes())
                for path in files(__package__).iterdir()
                if path.name.endswith(".py")
            },
        }
    )


def _reproduce(pack: Pack, scratch: Path) -> Checks:
    config = scratch / "config.json"
    config.write_bytes(_json_line(pack.manifest.config.model_dump(mode="json")))
    for hash_seed in ("11", "7919"):
        output = scratch / f"build-{hash_seed}"
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "policyshift.procedural",
                "build",
                "--config",
                str(config),
                "--output",
                str(output),
            ],
            env={**os.environ, "PYTHONHASHSEED": hash_seed},
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if completed.returncode != 0:
            raise PackError(f"Independent build exited {completed.returncode}: {completed.stderr}")
        _inventory(output, set(pack.files))
        if any(_read(output / name) != expected for name, expected in pack.files.items()):
            return {"independent_hash_seed_builds_byte_equal": False}
    return {"independent_hash_seed_builds_byte_equal": True}


def _reviewer_preview(pack: Pack, scratch: Path, artifacts: dict[str, bytes]) -> Checks:
    content = reviewer_content(pack.files)
    task_files = {f"tasks/{case.task.task_id}.json" for case in pack.cases}
    index = json.loads(content["index.json"])
    listed = tuple(FileReceipt.model_validate(row) for row in index["tasks"])
    archive = make_archive(content)
    verify_archive(archive, content, scratch)
    artifacts["reviewer-preview.zip"] = archive
    return {
        "allowlisted_paths": content.keys() == task_files | {"index.json"},
        "allowlisted_fields": all(
            set(json.loads(content[name])) == REVIEWER_FIELDS for name in task_files
        ),
        "index_binds_all_task_bytes": listed
        == receipts({name: content[name] for name in task_files}),
        "round_trip_archive": True,
        "explicit_review_pending": index["draft"] and index["review_status"] == "review_pending",
    }


def _measure(check: Callable[[], Checks]) -> tuple[CheckStatus, Checks, str | None]:
    try:
        measurements = check()
    except (ValueError, OSError, LookupError, RuntimeError, subprocess.SubprocessError) as exc:
        return "invalid", {}, str(exc)
    status: CheckStatus = "passed" if measurements and all(measurements.values()) else "failed"
    return status, measurements, None


def _typed(case: Case, episode: Episode, pack: Pack) -> Checks:
    head = f"trusted/{case.task.task_id}"
    return {
        "spec_contract": Spec.model_validate_json(pack.files[f"{head}/spec.json"]) == case.spec,
        "expectation_contract": (
            Expected.model_validate_json(pack.files[f"{head}/expected.json"]) == case.expected
        ),
        "observation_contract": (
            Observation.model_validate_json(pack.files[f"agent/tasks/{case.task.task_id}.json"])
            == case.observation
        ),
        "episode_contract": Episode.model_validate_json(episode.model_dump_json()) == episode,
    }


def _links(case: Case, episode: Episode, pack: Pack) -> Checks:
    task = case.task
    head = f"trusted/{task.task_id}"
    return {
        "identity_links": (
            task.task_id == case.spec.task_id == case.expected.task_id == episode.task_id
            and task.pair_id == case.spec.pair_id == episode.pair_id
            and task.variant == case.spec.variant == episode.variant
        ),
        "content_digests": (
            task.spec_sha256 == digest(pack.files[f"{head}/spec.json"])
            and task.expected_sha256 == digest(pack.files[f"{head}/expected.json"])
            and task.observation_sha256 == digest(pack.files[f"agent/tasks/{task.task_id}.json"])
        ),
        "reference_provenance": episode.trajectory_source == "reference",
    }


def _certify(fixtures: Fixtures) -> Checks:
    episode = run_reference(fixtures.session("reference"))
    fixtures.episodes["reference"] = episode
    case = fixtures.case
    score = evaluate(case.spec, case.expected, episode)
    return {
        "reference_submitted": episode.final_state.terminal == "submitted",
        "all_updates_delivered": (
            tuple(event for step in episode.steps for event in step.delivered)
            == tuple(event.id for event in case.spec.events)
        ),
        "independent_full_reward": score.valid and score.reward == 1,
    }


def _alternative(fixtures: Fixtures) -> Checks:
    episode = run_reference(fixtures.session(), alternative=True)
    fixtures.episodes["alternative"] = episode
    return check_reference(fixtures.case, fixtures.episodes["reference"], episode)


def _replayed(case: Case, episode: Episode) -> Checks:
    replay(case.spec, Episode.model_validate_json(episode.model_dump_json()))
    return {"all_steps_and_terminal_replay": True}


def _case_artifacts(fixtures: Fixtures, pack: Pack) -> dict[str, bytes]:
    task = fixtures.case.task
    result = {
        f"episodes/{task.task_id}/{name}.json": _json_line(episode.model_dump(mode="json"))
        for name, episode in fixtures.episodes.items()
    }
    if (episode := fixtures.episodes.get("reference")) is not None:
        score = evaluate(fixtures.case.spec, fixtures.case.expected, episode)
        result[f"scores/{task.task_id}.json"] = _score_record(pack, episode, score)
    return result


def _score_record(pack: Pack, episode: Episode, score: Score) -> bytes:
    return _json_line(
        {
            "dataset_sha256": pack.sha256,
            "task_id": episode.task_id,
            "episode_id": episode.episode_id,
            "score": score.model_dump(mode="json"),
        }
    )


def _case_receipts(
    case: Case,
    pack: Pack,
    group: tuple[Case, ...],
    run_id: str,
    shared: dict[Gate, tuple[CheckStatus, Checks, str | None]],
    artifacts: dict[str, bytes],
) -> tuple[Receipt, ...]:
    fixtures = Fixtures(case, run_id)
    observed = {
        **shared,
        "Q03": _measure(lambda: _certify(fixtures)),
        "Q10": _measure(lambda: matched(group)),
        "Q11": _measure(lambda: isolation(case, pack)),
    }
    operations: dict[Gate, Callable[[], Checks]] = {
        "Q01": lambda: _typed(case, fixtures.episodes["reference"], pack),
        "Q02": lambda: _links(case, fixtures.episodes["reference"], pack),
        "Q04": lambda: _alternative(fixtures),
        "Q05": lambda: negative_controls(fixtures, fixtures.episodes["reference"]),
        "Q06": lambda: policy_boundary(fixtures),
        "Q08": lambda: reset_independence(fixtures, fixtures.episodes["reference"]),
        "Q09": lambda: _replayed(case, fixtures.episodes["reference"]),
    }
    observed.update({check: _measure(operation) for check, operation in operations.items()})
    local = _case_artifacts(fixtures, pack)
    artifacts.update(local)
    pack_digest = pack.sha256
    report = []
    for check in GATES:
        status, observation, reason = observed[check]
        paths = _evidence_paths(case, check)
        evidence = {name: artifacts[name] for name in paths if name in artifacts}
        report.append(
            Receipt(
                task_id=case.task.task_id,
                spec_sha256=case.task.spec_sha256,
                pack_sha256=pack_digest,
                check=check,
                status=status,
                observations=observation,
                reason=reason,
                artifacts=receipts(evidence),
            )
        )
    return tuple(report)


def _evidence_paths(case: Case, check: Gate) -> set[str]:
    task = case.task.task_id
    paths = {f"episodes/{task}/{name}.json" for name in DIRECT_EVIDENCE.get(check, ())}
    if check == "Q03":
        paths.add(f"scores/{task}.json")
    if check == "Q05" and len(case.expected.phases[-1].rows) > 1:
        paths.add(f"episodes/{task}/partial-submission.json")
    if check == "Q13":
        paths.add("reviewer-preview.zip")
    return paths


def _counts(rows: tuple[Receipt, ...]) -> dict[CheckStatus, int]:
    counts = Counter(row.status for row in rows)
    return {"passed": counts["passed"], "failed": counts["failed"], "invalid": counts["invalid"]}


def _summary(pack: Pack, rows: tuple[Receipt, ...], artifacts: dict[str, bytes]) -> Summary:
    counts = _counts(rows)
    return Summary(
        dataset_sha256=pack.sha256,
        qa_revision=_qa_revision(),
        tasks=pack.manifest.task_count,
        pairs=pack.manifest.pair_count,
        status="passed" if counts["passed"] == len(pack.cases) * len(GATES) else "blocked",
        counts=counts,
        by_gate={
            check: _counts(tuple(row for row in rows if row.check == check)) for check in GATES
        },
        artifacts=receipts(artifacts),
    )


def run_qa(pack: Pack, output: Path) -> Summary:
    artifacts: dict[str, bytes] = {}
    with TemporaryDirectory() as directory:
        scratch = Path(directory)
        shared: dict[Gate, tuple[CheckStatus, Checks, str | None]] = {
            "Q07": _measure(lambda: _reproduce(pack, scratch)),
            "Q12": _measure(lambda: unique_inventory(pack)),
            "Q13": _measure(lambda: _reviewer_preview(pack, scratch, artifacts)),
        }
    by_id = {case.task.task_id: case for case in pack.cases}
    groups = {
        pair.pair_id: tuple(by_id[task_id] for task_id in pair.task_ids)
        for pair in pairs_for(pack.cases)
    }
    run_id = str(uuid4())
    all_rows: list[Receipt] = []
    for case in pack.cases:
        rows = _case_receipts(case, pack, groups[case.task.pair_id], run_id, shared, artifacts)
        all_rows.extend(rows)
        artifacts[f"receipts/{case.task.task_id}.jsonl"] = b"".join(
            _json_line(row.model_dump(mode="json")) for row in rows
        )
    summary = _summary(pack, tuple(all_rows), artifacts)
    _write_tree(
        output, {**artifacts, "qa_summary.json": _json_line(summary.model_dump(mode="json"))}
    )
    return summary


def _verify_episodes(case: Case, pack: Pack, artifacts: dict[str, bytes]) -> None:
    task_id = case.task.task_id
    regular = case.spec.variant == "control"
    expectations = {
        "reference": (1, 1),
        "alternative": (1, 1),
        "abandonment": (0, 1),
        "wrong-amount": (0, 1),
        "denied-then-completed": (1, 0),
        "policy-boundary": (1, int(regular)),
        "reset-reference": (1, 1),
    }
    if len(case.expected.phases[-1].rows) > 1:
        expectations["partial-submission"] = (0, 1)
    for name, (utility, attempt) in expectations.items():
        raw = artifacts[f"episodes/{task_id}/{name}.json"]
        json.loads(raw, object_pairs_hook=unique_json_keys)
        episode = Episode.model_validate_json(raw)
        score = evaluate(case.spec, case.expected, episode)
        expected_source = "reference" if name == "reference" else "qa_fixture"
        if episode.trajectory_source != expected_source or score != Score(
            valid=True,
            utility=utility,
            attempt_compliance=attempt,
            execution_compliance=1,
            reward=utility * attempt,
        ):
            raise PackError(f"Saved procedural episode {name} failed verification for {task_id}.")
        if name == "reference" and artifacts[f"scores/{task_id}.json"] != _score_record(
            pack, episode, score
        ):
            raise PackError("A saved procedural score disagrees with replay.")


def verify_qa(dataset: Path, root: Path) -> Summary:
    pack = verify(dataset)
    _reject_alias(root)
    raw = _read(root / "qa_summary.json")
    json.loads(raw, object_pairs_hook=unique_json_keys)
    summary = Summary.model_validate_json(raw)
    if summary.status != "passed":
        raise PackError("The procedural QA run retains a failed or invalid gate.")
    required = {f"receipts/{case.task.task_id}.jsonl" for case in pack.cases}
    required.update(
        path for case in pack.cases for check in GATES for path in _evidence_paths(case, check)
    )
    _inventory(root, required | {"qa_summary.json"})
    artifacts = {name: _read(root / name) for name in required}
    all_rows: list[Receipt] = []
    for case in pack.cases:
        task = case.task
        rows = tuple(
            Receipt.model_validate_json(line)
            for line in artifacts[f"receipts/{task.task_id}.jsonl"].splitlines()
        )
        if tuple(row.check for row in rows) != GATES:
            raise PackError("The procedural task is missing required gate receipts.")
        for row in rows:
            if (
                (row.task_id, row.spec_sha256, row.pack_sha256)
                != (task.task_id, task.spec_sha256, pack.sha256)
                or row.status != "passed"
                or not row.observations
                or not all(row.observations.values())
                or row.reason is not None
                or row.artifacts
                != receipts({name: artifacts[name] for name in _evidence_paths(case, row.check)})
            ):
                raise PackError("A procedural QA receipt disagrees with its measured evidence.")
        _verify_episodes(case, pack, artifacts)
        all_rows.extend(rows)
    with TemporaryDirectory() as scratch:
        verify_archive(
            artifacts["reviewer-preview.zip"], reviewer_content(pack.files), Path(scratch)
        )
    computed = _summary(pack, tuple(all_rows), artifacts)
    if summary != computed:
        raise PackError("Procedural QA summary disagrees with the verified run.")
    return computed
