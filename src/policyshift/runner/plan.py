"""Freeze exact offline assignments and source bindings before collection."""

import json
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from policyshift.actions import Identifier
from policyshift.core import Contract, sha256_json, unique_json_keys
from policyshift.dataset import (
    Digest,
    PackError,
    _inventory,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
    verify_dataset,
)
from policyshift.department_report import Variant
from policyshift.procedural.qa import verify_qa
from policyshift.procedural.spec import VARIANTS, digest
from policyshift.qa import inspect_qa
from policyshift.qa_models import GATES, source_revision
from policyshift.runner.environment import DatasetKind, Task, load_tasks
from policyshift.runner.interface import Behavior, HarnessName, Limits


class Selector(Contract):
    scenario: Identifier
    seed: Annotated[int, Field(ge=0)]


class Settings(Contract):
    dataset_kind: DatasetKind
    select: Annotated[tuple[Selector, ...], Field(min_length=1)]
    harness: HarnessName = "history"
    behavior: Behavior = "complete"
    repetitions: Annotated[int, Field(ge=1, le=5)] = 1
    limits: Limits = Limits()

    @model_validator(mode="after")
    def unique_selection(self) -> Self:
        if len(set(self.select)) != len(self.select):
            raise ValueError("Each complete triplet can be selected only once.")
        return self


class Assignment(Contract):
    id: Digest
    task_id: Digest
    pair_id: Digest
    family: str
    scenario: Identifier
    seed: int
    variant: Variant
    repetition: int
    action_cap: int
    action_schema_sha256: Digest


class Qualification(Contract):
    summary_sha256: Digest
    receipts_passed: Annotated[int, Field(gt=0)]


class Plan(Contract):
    schema_version: Literal["m13-v1"] = "m13-v1"
    provider: Literal["local-mock-policy-v1"] = "local-mock-policy-v1"
    trajectory_source: Literal["offline_mock"] = "offline_mock"
    approved_spend_usd_micros: Literal[0] = 0
    review_status: Literal["review_pending"] = "review_pending"
    stopping_rule: Literal["first_infrastructure_failure"] = "first_infrastructure_failure"
    settings: Settings
    dataset_sha256: Digest
    qualification: Qualification
    source_sha256: Digest
    assignments: tuple[Assignment, ...]

    @property
    def sha256(self) -> str:
        return digest(_json_line(self.model_dump(mode="json")))


def read_json(path: Path) -> bytes:
    raw = _read(path)
    json.loads(raw, object_pairs_hook=unique_json_keys)
    return raw


def _source() -> str:
    packages = ("policyshift.runner", "policyshift.procedural", "policyshift.hardening")
    hashes = {
        f"{package}/{path.name}": digest(path.read_bytes())
        for package in packages
        for path in files(package).iterdir()
        if path.name.endswith((".py", ".json"))
    }
    hashes["legacy"] = source_revision()
    hashes["legacy_script"] = digest(
        files("policyshift.experiments").joinpath("baseline.py").read_bytes()
    )
    return sha256_json(hashes)


def _plan(
    dataset_sha256: str,
    tasks: tuple[Task, ...],
    settings: Settings,
    certification: Qualification,
) -> Plan:
    keys = sha256_json([dataset_sha256, settings.model_dump(mode="json")])
    assignments: list[Assignment] = []
    for selection in settings.select:
        group = tuple(
            task
            for task in tasks
            if (task.scenario, task.seed) == (selection.scenario, selection.seed)
        )
        if (
            tuple(task.variant for task in group) != VARIANTS
            or len({t.pair_id for t in group}) != 1
        ):
            raise PackError(
                f"{selection.scenario}/{selection.seed} has no complete matched triplet."
            )
        for repetition in range(1, settings.repetitions + 1):
            assignments.extend(
                Assignment(
                    id=sha256_json([keys, task.task_id, repetition]),
                    task_id=task.task_id,
                    pair_id=task.pair_id,
                    family=task.family,
                    scenario=task.scenario,
                    seed=task.seed,
                    variant=task.variant,
                    repetition=repetition,
                    action_cap=task.spec.max_actions,
                    action_schema_sha256=sha256_json(task.schema),
                )
                for task in group
            )
    return Plan(
        settings=settings,
        dataset_sha256=dataset_sha256,
        qualification=certification,
        source_sha256=_source(),
        assignments=tuple(assignments),
    )


def freeze(dataset: Path, qa: Path, settings: Settings, output: Path) -> Plan:
    kind = settings.dataset_kind
    dataset_hash, tasks = load_tasks(dataset, kind)
    if kind == "procedural":
        summary = verify_qa(dataset, qa)
        qualified = Qualification(
            summary_sha256=digest(_json_line(summary.model_dump(mode="json"))),
            receipts_passed=summary.counts["passed"],
        )
    else:
        legacy = verify_dataset(dataset)
        legacy_summary, receipts = inspect_qa(legacy, qa)
        count = len(tasks) * len(GATES)
        if (
            legacy_summary.automated_status != "passed"
            or legacy_summary.counts["passed"] != count
            or len(receipts) != count
        ):
            raise PackError("All required legacy automated gates must pass before freezing.")
        qualified = Qualification(
            summary_sha256=digest(_json_line(legacy_summary.model_dump(mode="json"))),
            receipts_passed=count,
        )
    plan = _plan(dataset_hash, tasks, settings, qualified)
    _write_tree(
        output,
        {
            "plan.json": _json_line(plan.model_dump(mode="json")),
            "SHA256SUMS": f"{plan.sha256}  plan.json\n".encode(),
        },
    )
    return plan


def load_plan(dataset: Path, frozen: Path) -> tuple[Plan, dict[str, Task]]:
    _reject_alias(frozen)
    _inventory(frozen, {"plan.json", "SHA256SUMS"})
    raw = read_json(frozen / "plan.json")
    plan = Plan.model_validate_json(raw)
    dataset_hash, tasks = load_tasks(dataset, plan.settings.dataset_kind)
    wanted = _plan(dataset_hash, tasks, plan.settings, plan.qualification)
    if (
        wanted != plan
        or plan.qualification.receipts_passed != len(tasks) * len(GATES)
        or raw != _json_line(plan.model_dump(mode="json"))
        or _read(frozen / "SHA256SUMS") != f"{plan.sha256}  plan.json\n".encode()
    ):
        raise PackError("Frozen plan disagrees with the dataset, source, or assignments.")
    return plan, {task.task_id: task for task in tasks}
