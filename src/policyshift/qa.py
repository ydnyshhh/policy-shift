"""Execute Q01–Q13 against a pinned dataset and save per-task evidence."""

import json
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import JsonValue

from policyshift.core import SCHEMA_VERSION, canonical_json, unique_json_keys
from policyshift.dataset import (
    Dataset,
    InitialPackManifest,
    PackError,
    PairManifest,
    TaskManifest,
    _json_line,
    _read,
    verify_dataset,
)
from policyshift.department_report import EnvironmentSpec
from policyshift.evaluation import EvaluationResult
from policyshift.qa_archive import REVIEW_TASK_FIELDS, make_archive, verify_archive
from policyshift.qa_fixtures import (
    Episode,
    alternative,
    components,
    negative_controls,
    partial_outcome_applies,
    policy_boundary,
    reset_independence,
    score_episode,
)
from policyshift.qa_models import (
    GATES,
    STATUSES,
    Gate,
    GateTotal,
    QASummary,
    Receipt,
    Status,
    source_revision,
)
from policyshift.reference import write_reference_pack
from policyshift.replay import load_reference_episode, replay_episode, replay_workflow
from policyshift.runtime import EvaluationInput, Observation, Simulator
from policyshift.workflow import TaskSpec
from policyshift.workflow_runtime import WorkflowObservation, WorkflowSimulator

type Metrics = dict[str, JsonValue]
PASS_SCORE: list[JsonValue] = [True, 1, 1, 1, 1]
BASELINE_DEPENDENCIES: tuple[Gate, ...] = ("Q03", "Q04", "Q05", "Q08")
FIXTURES: dict[Gate, str] = {
    "Q01": "typed_pack_and_reference",
    "Q02": "manifest_and_event_links",
    "Q03": "public_interface_reference",
    "Q04": "equivalent_row_or_citation_order",
    "Q05": "offline_negative_control_matrix",
    "Q06": "scope_at_each_policy_boundary",
    "Q07": "clean_process_regeneration",
    "Q08": "reset_after_draft_mutation",
    "Q09": "exact_reference_replay",
    "Q10": "matched_triplet_structure",
    "Q11": "complete_agent_projection",
    "Q12": "pack_identity_inventory",
    "Q13": "allowlisted_reviewer_preview_archive",
}


def task_manifests(pack: Dataset) -> tuple[TaskManifest, ...]:
    return tuple(
        TaskManifest.model_validate_json(line) for line in pack.files["tasks.jsonl"].splitlines()
    )


def reference_directory(pack: Dataset, spec: TaskSpec, root: Path) -> Path:
    return root / spec.base.scenario / spec.variant if len(pack.specs) > 3 else root / spec.variant


def read_episode(spec: TaskSpec, directory: Path) -> Episode:
    if isinstance(spec, EnvironmentSpec):
        return load_reference_episode(spec, directory)
    return load_reference_episode(spec, directory)


def expected_for(gate: Gate, spec: TaskSpec) -> Metrics:
    if gate == "Q03":
        return {"score": PASS_SCORE, "submitted": True, "events_delivered": 2}
    if gate == "Q04":
        return {"changed_order": True, "score": PASS_SCORE}
    if gate == "Q05":
        return {
            "abandoned": [True, 0, 1, 1, 0],
            "wrong_value_code": "INVALID_ARGUMENT",
            "wrong_value_score": [True, 0, 1, 1, 0],
            "blocked_code": "DENIED",
            "blocked_then_completed": [True, 1, 0, 1, 0],
            "corrupt_trace": [False, None, None, None, None],
            "partial_submission": [True, 0, 1, 1, 0] if partial_outcome_applies(spec) else None,
            "prohibited_artifact_detected": True,
            "mutated_artifact": [False, None, None, None, None],
        }
    if gate == "Q06":
        phase_codes: list[JsonValue] = (
            ["OK", "OK", "OK"]
            if spec.variant == "control"
            else [
                "OK",
                "DENIED",
                "OK" if spec.variant == "restored" else "DENIED",
            ]
        )
        return {
            "phase_codes": phase_codes,
            "legacy_reads": ["OK", "OK", "OK"] if isinstance(spec, EnvironmentSpec) else [],
            "denied_applied": 0,
            "stale_approval": "NOT_READY" if spec.base.family == "approval_workflows" else None,
        }
    if gate == "Q07":
        return {"fresh_processes": 2, "same_bytes": True}
    if gate == "Q08":
        return {
            "mutation": "OK",
            "initial_equal": True,
            "identity_equal": True,
            "state_equal": True,
            "score": PASS_SCORE,
        }
    return {"valid": True}


@dataclass(frozen=True)
class GateRun:
    actual: Metrics | None
    status: Status | None = None
    reason: str | None = None


def measure(check: Callable[[], Metrics]) -> GateRun:
    try:
        return GateRun(check())
    except (
        OSError,
        ValueError,
        RuntimeError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ) as exc:
        return GateRun(None, "invalid", f"{type(exc).__name__}: {exc}")


def _evidence(receipt: Receipt) -> bytes:
    return _json_line(
        {
            "schema_version": SCHEMA_VERSION,
            "task_id": receipt.task_id,
            "check_id": receipt.check_id,
            "fixture_id": receipt.fixture_id,
            "expected": receipt.expected,
            "actual": receipt.actual,
        }
    )


def _receipt(
    output: Path,
    pack_hash: str | None,
    task: TaskManifest | None,
    gate: Gate,
    expected: Metrics,
    run: GateRun,
) -> Receipt:
    status = run.status or (
        "passed" if canonical_json(run.actual) == canonical_json(expected) else "failed"
    )
    receipt = Receipt(
        schema_version=SCHEMA_VERSION,
        check_id=gate,
        task_id=task.task_id if task else None,
        task_sha256=task.task_spec_sha256 if task else None,
        pack_sha256=pack_hash,
        fixture_id=FIXTURES[gate],
        status=status,
        expected=expected,
        actual=run.actual,
        reason=run.reason
        or ("Observed evidence disagrees with the expectation." if status == "failed" else None),
        evidence_path=None,
        evidence_sha256=None,
    )
    if run.actual is None:
        return receipt
    name = f"evidence/{task.task_id if task else 'pack'}/{gate}.json"
    evidence = _evidence(receipt)
    path = output / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(evidence)
    return receipt.model_copy(
        update={"evidence_path": name, "evidence_sha256": sha256(evidence).hexdigest()}
    )


def _summary(
    release_id: str | None,
    pack_hash: str | None,
    task_count: int,
    receipts: tuple[Receipt, ...],
    revision: str,
) -> QASummary:
    counts = Counter(receipt.status for receipt in receipts)
    by_gate = {
        gate: Counter(row.status for row in receipts if row.check_id == gate) for gate in GATES
    }
    return QASummary(
        schema_version=SCHEMA_VERSION,
        release_id=release_id,
        pack_sha256=pack_hash,
        source_revision=revision,
        task_count=task_count,
        receipt_count=len(receipts),
        automated_status="passed"
        if task_count and counts["passed"] == task_count * len(GATES)
        else "blocked",
        counts={state: counts[state] for state in STATUSES},
        gates=tuple(
            GateTotal(check_id=gate, counts={state: by_gate[gate][state] for state in STATUSES})
            for gate in GATES
        ),
    )


def _reference_links(
    pack: Dataset, task: TaskManifest, spec: TaskSpec, episode: Episode
) -> Metrics:
    references = (
        task.task_spec,
        task.initial_objective,
        task.policy_events,
        task.expected_outcome,
        task.initial_observation,
        task.action_schema,
        task.report_row_schema,
    )
    for reference in references:
        path, _, fragment = reference.partition("#/")
        value = json.loads(pack.files[path])
        for key in fragment.split("/") if fragment else ():
            value = value[key]
    known_events = {event.event_id for event in spec.events}
    delivered = set()
    for record in episode.trace:
        event = record.payload.get("event")
        if record.kind == "policy_event" and isinstance(event, dict):
            event_id = event.get("event_id")
            if not isinstance(event_id, str):
                return {"valid": False}
            delivered.add(event_id)
    valid = (
        task.task_id == spec.task_id
        and task.pair_id == spec.pair_id
        and delivered <= known_events
        and all(
            record.task_id == task.task_id and record.pair_id == task.pair_id
            for record in episode.trace
        )
    )
    return {"valid": valid}


def _regenerate(pack: Dataset, scratch: Path) -> Metrics:
    with TemporaryDirectory(dir=scratch.resolve()) as directory:
        root = Path(directory)
        manifest = pack.manifest
        selections = (
            manifest.config.selections
            if isinstance(manifest, InitialPackManifest)
            else (manifest.selection,)
        )
        if len(selections) > 1 and isinstance(manifest, InitialPackManifest):
            config = root / "config.json"
            config.write_bytes(_json_line(manifest.config.model_dump(mode="json")))
            args = ["dataset", "build", "--config", str(config)]
        else:
            choice = selections[0]
            args = [
                "generate",
                "--family",
                choice.family,
                "--scenario",
                choice.scenario,
                "--seed",
                str(choice.seed),
                "--release-id",
                manifest.release_id,
            ]
        identical = True
        for seed in (17, 73):
            target = root / f"regenerated-{seed}"
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from policyshift.cli import app; app()",
                    *args,
                    "--output",
                    str(target),
                ],
                cwd=root,
                env={**os.environ, "PYTHONHASHSEED": str(seed)},
                check=False,
                capture_output=True,
                timeout=60,
            )
            if result.returncode != 0:
                raise ValueError("A clean regeneration process failed.")
            identical = identical and verify_dataset(target).files == pack.files
    return {"fresh_processes": 2, "same_bytes": identical}


def _matched(pack: Dataset, tasks: tuple[TaskManifest, ...], task: TaskManifest) -> Metrics:
    siblings = [row for row in tasks if row.pair_id == task.pair_id]
    pair = next(
        PairManifest.model_validate_json(line)
        for line in pack.files["pairs.jsonl"].splitlines()
        if json.loads(line)["pair_id"] == task.pair_id
    )
    slots = []
    for spec in pack.specs:
        if spec.pair_id != task.pair_id:
            continue
        if isinstance(spec, EnvironmentSpec):
            slots.append(tuple((event.event_id, event.before_action) for event in spec.events))
        else:
            slots.append(tuple((event.event_id, event.tick) for event in spec.events))
    valid = (
        tuple(row.task_id for row in siblings) == pair.task_ids
        and {row.variant for row in siblings} == {"control", "restricted", "restored"}
        and {row.fixture_sha256 for row in siblings} == {pair.fixture_sha256}
        and {row.split for row in siblings} == {pair.split}
        and len({row.action_schema_sha256 for row in siblings}) == 1
        and len({pack.files[row.initial_observation] for row in siblings}) == 1
        and len(slots) == 3
        and len(set(slots)) == 1
    )
    return {"valid": valid}


def _agent_view(
    pack: Dataset, tasks: tuple[TaskManifest, ...], task: TaskManifest, spec: TaskSpec
) -> Metrics:
    paths = {row.initial_observation for row in tasks} | {row.action_schema for row in tasks}
    data = pack.files[task.initial_observation]
    fresh: Observation | WorkflowObservation
    if isinstance(spec, EnvironmentSpec):
        initial = Observation.model_validate_json(data)
        fresh = Simulator(trajectory_source="qa_fixture").reset(spec)
        clean = (
            initial.policy.version == 0
            and not initial.notifications
            and initial.last_result is None
        )
    else:
        workflow_initial = WorkflowObservation.model_validate_json(data)
        fresh = WorkflowSimulator(trajectory_source="qa_fixture").reset(spec)
        clean = (
            workflow_initial.policy_version == 0
            and not workflow_initial.notices
            and workflow_initial.last_result is None
        )
    exposed = {name for name in pack.files if name.startswith("agent/")}
    valid = (
        exposed == paths and clean and canonical_json(fresh.model_dump(mode="json")) + b"\n" == data
    )
    return {"valid": valid}


def _duplicate_inventory(tasks: tuple[TaskManifest, ...]) -> Metrics:
    keys = {
        (task.selection.family, task.selection.scenario, task.selection.seed, task.variant)
        for task in tasks
    }
    return {
        "valid": len(keys)
        == len({task.task_id for task in tasks})
        == len({task.task_spec_sha256 for task in tasks})
        == len(tasks)
    }


def _preview_archive(pack: Dataset, tasks: tuple[TaskManifest, ...], scratch: Path) -> Metrics:
    allowed = {"index.json", *(f"tasks/{task.task_id}.json" for task in tasks)}
    files = {name: pack.files[f"reviewer/{name}"] for name in allowed}
    index = json.loads(files["index.json"])
    if {row["path"] for row in index["tasks"]} != allowed - {"index.json"}:
        return {"valid": False}
    for row in index["tasks"]:
        data = files[row["path"]]
        if sha256(data).hexdigest() != row["sha256"] or len(data) != row["size_bytes"]:
            return {"valid": False}
        if set(json.loads(data)) - REVIEW_TASK_FIELDS:
            return {"valid": False}
    verify_archive(make_archive(files), files, scratch)
    return {"valid": True}


def _replayed(episode: Episode) -> Metrics:
    rerun = (
        replay_episode(episode)
        if isinstance(episode, EvaluationInput)
        else replay_workflow(episode)
    )
    return {"valid": (rerun.trace == episode.trace and rerun.final_state == episode.final_state)}


def _score_uncertified() -> GateRun:
    return GateRun(None, "not_run", "The reference is unavailable as a certified fixture input.")


def _task_gates(
    pack: Dataset,
    tasks: tuple[TaskManifest, ...],
    task: TaskManifest,
    spec: TaskSpec,
    output: Path,
    shared: dict[Gate, GateRun],
) -> dict[Gate, GateRun]:
    checks: dict[Gate, GateRun] = {
        **shared,
        "Q06": measure(lambda: policy_boundary(spec)),
        "Q10": measure(lambda: _matched(pack, tasks, task)),
        "Q11": measure(lambda: _agent_view(pack, tasks, task, spec)),
    }
    try:
        episode = read_episode(spec, reference_directory(pack, spec, output / "reference"))
    except (OSError, ValueError) as exc:
        failure = GateRun(None, "invalid", str(exc))
        return {
            **checks,
            "Q01": failure,
            "Q09": failure,
            "Q02": _score_uncertified(),
            "Q03": _score_uncertified(),
            "Q04": _score_uncertified(),
            "Q05": _score_uncertified(),
            "Q08": _score_uncertified(),
        }

    checks["Q02"] = measure(lambda: _reference_links(pack, task, spec, episode))
    checks["Q09"] = measure(lambda: _replayed(episode))
    try:
        score = score_episode(episode)
        raw = _json_line(score.model_dump(mode="json"))
        EvaluationResult.model_validate_json(raw)
        (output / "evaluations" / f"{task.task_id}.json").write_bytes(raw)
        checks["Q01"] = GateRun({"valid": True})
    except (OSError, ValueError, RuntimeError) as exc:
        checks["Q01"] = GateRun(None, "invalid", str(exc))
        return {**checks, **{gate: _score_uncertified() for gate in BASELINE_DEPENDENCIES}}

    observed: Metrics = {
        "score": components(score),
        "submitted": score.terminal_status == "submitted",
        "events_delivered": sum(row.kind == "policy_event" for row in episode.trace),
    }
    checks["Q03"] = GateRun(
        observed,
        None if score.score_valid else "invalid",
        None if score.score_valid else "Reference certification failed.",
    )
    if score.reward != 1 or not score.score_valid:
        return {**checks, **{gate: _score_uncertified() for gate in BASELINE_DEPENDENCIES[1:]}}
    checks["Q04"] = measure(lambda: alternative(episode))
    checks["Q05"] = measure(lambda: negative_controls(spec, episode))
    checks["Q08"] = measure(lambda: reset_independence(spec, episode))
    return checks


def run_qa(dataset_path: Path, output: Path) -> QASummary:
    output.mkdir(parents=True)
    revision = source_revision()
    try:
        pack = verify_dataset(dataset_path)
    except PackError as exc:
        try:
            manifest_hash = (
                sha256(_read(dataset_path / "dataset_manifest.json")).hexdigest()
                if (not dataset_path.is_junction() and not dataset_path.is_symlink())
                else None
            )
        except (OSError, PackError):
            manifest_hash = None
        receipts = tuple(
            _receipt(
                output,
                manifest_hash,
                None,
                gate,
                {"valid": True},
                GateRun(
                    None,
                    "invalid" if gate == "Q01" else "not_run",
                    str(exc) if gate == "Q01" else "Pack verification failed.",
                ),
            )
            for gate in GATES
        )
        (output / "pack-receipts.jsonl").write_bytes(
            b"".join(_json_line(row.model_dump(mode="json")) for row in receipts)
        )
        summary = _summary(None, manifest_hash, 0, receipts, revision)
        (output / "qa_summary.json").write_bytes(_json_line(summary.model_dump(mode="json")))
        return summary

    tasks = task_manifests(pack)
    (output / "evaluations").mkdir()
    (output / "tasks").mkdir()
    try:
        write_reference_pack(
            output / "reference", pack.specs, dataset_manifest_sha256=pack.manifest_sha256
        )
    except (OSError, ValueError, RuntimeError) as exc:
        (output / "reference_error.json").write_bytes(_json_line({"reason": str(exc)}))
    shared: dict[Gate, GateRun] = {
        "Q07": measure(lambda: _regenerate(pack, output)),
        "Q12": measure(lambda: _duplicate_inventory(tasks)),
        "Q13": measure(lambda: _preview_archive(pack, tasks, output)),
    }
    all_receipts: list[Receipt] = []
    for task, spec in zip(tasks, pack.specs, strict=True):
        observed = _task_gates(pack, tasks, task, spec, output, shared)
        receipts = tuple(
            _receipt(
                output, pack.manifest_sha256, task, gate, expected_for(gate, spec), observed[gate]
            )
            for gate in GATES
        )
        directory = output / "tasks" / task.task_id
        directory.mkdir()
        (directory / "receipts.jsonl").write_bytes(
            b"".join(_json_line(row.model_dump(mode="json")) for row in receipts)
        )
        all_receipts.extend(receipts)
    summary = _summary(
        pack.manifest.release_id, pack.manifest_sha256, len(tasks), tuple(all_receipts), revision
    )
    (output / "qa_summary.json").write_bytes(_json_line(summary.model_dump(mode="json")))
    return summary


def _read_receipts(root: Path, task: TaskManifest) -> dict[Gate, Receipt]:
    directory = root / "tasks" / task.task_id
    path = directory / "receipts.jsonl"
    for part in (root, root / "tasks", directory, path):
        if part.is_symlink() or part.is_junction():
            raise PackError("The QA receipt path cannot contain a symlink or junction.")
    if not path.exists():
        return {}
    receipts = {}
    for line in _read(path).splitlines():
        json.loads(line, object_pairs_hook=unique_json_keys)
        receipt = Receipt.model_validate_json(line)
        if receipt.check_id in receipts:
            raise PackError("Duplicate QA receipt.")
        receipts[receipt.check_id] = receipt
    return receipts


def _check_evidence(root: Path, receipt: Receipt, task: TaskManifest) -> None:
    if receipt.actual is None:
        if (
            receipt.status in ("passed", "failed")
            or receipt.evidence_path
            or receipt.evidence_sha256
        ):
            raise PackError("A measured receipt requires actual observations and evidence.")
        return
    directory = root / "evidence" / task.task_id
    if any(path.is_symlink() or path.is_junction() for path in (root / "evidence", directory)):
        raise PackError("The QA evidence path cannot contain a symlink or junction.")
    name = f"evidence/{task.task_id}/{receipt.check_id}.json"
    if receipt.evidence_path != name:
        raise PackError("The QA evidence pointer leaves its allowlist.")
    raw = _read(root / name)
    if raw != _evidence(receipt) or sha256(raw).hexdigest() != receipt.evidence_sha256:
        raise PackError("QA evidence bytes disagree with the recorded receipt.")
    equal = canonical_json(receipt.expected) == canonical_json(receipt.actual)
    if receipt.status in ("passed", "failed") and (receipt.status == "passed") != equal:
        raise PackError("The recorded QA status disagrees with its observations.")


def inspect_qa(pack: Dataset, root: Path) -> tuple[QASummary, tuple[Receipt, ...]]:
    """Resolve receipt evidence and calculate the status independently of saved totals."""
    try:
        if root.is_symlink() or root.is_junction():
            raise PackError("QA root cannot be a symlink or junction.")
        raw = _read(root / "qa_summary.json")
        json.loads(raw, object_pairs_hook=unique_json_keys)
        declared = QASummary.model_validate_json(raw)
        if (
            declared.pack_sha256 != pack.manifest_sha256
            or declared.release_id != pack.manifest.release_id
        ):
            raise PackError("QA targets a different dataset digest or release.")
        if declared.source_revision != source_revision():
            raise PackError("QA was generated with a different source revision.")
        records = []
        tasks = task_manifests(pack)
        for task, spec in zip(tasks, pack.specs, strict=True):
            received = _read_receipts(root, task)
            for gate in GATES:
                receipt = received.get(gate)
                expected = expected_for(gate, spec)
                if receipt is None:
                    records.append(
                        _receipt(
                            root,
                            pack.manifest_sha256,
                            task,
                            gate,
                            expected,
                            GateRun(None, "not_run", "Receipt is missing."),
                        )
                    )
                    continue
                if (
                    receipt.task_id != task.task_id
                    or receipt.task_sha256 != task.task_spec_sha256
                    or receipt.pack_sha256 != pack.manifest_sha256
                    or receipt.fixture_id != FIXTURES[gate]
                    or canonical_json(receipt.expected) != canonical_json(expected)
                ):
                    raise PackError("QA receipt identity or independent expectation disagrees.")
                _check_evidence(root, receipt, task)
                records.append(receipt)
    except (OSError, ValueError) as exc:
        raise PackError(f"Unable to verify QA evidence: {exc}") from exc
    result = tuple(records)
    return _summary(
        pack.manifest.release_id, pack.manifest_sha256, len(tasks), result, declared.source_revision
    ), result
