"""Canonical local dataset packaging with separate agent, trusted and reviewer views."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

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
from policyshift.department_report import Variant
from policyshift.procedural.generate import generate
from policyshift.procedural.oracle import Expected, expected_for
from policyshift.procedural.runtime import ACTIONS, Observation, Session
from policyshift.procedural.spec import GENERATOR, VARIANTS, Complexity, Config, Spec, digest
from policyshift.workflow import Family

MANIFEST = "dataset_manifest.json"
REVIEWER_FIELDS = frozenset(
    {
        "task_id",
        "pair_id",
        "scenario",
        "seed",
        "variant",
        "split",
        "review_status",
        "organization",
        "instruction",
        "complexity",
        "records",
        "updates",
        "expected_phases",
    }
)


class Task(Contract):
    task_id: Digest
    pair_id: Digest
    family: Family
    scenario: str
    seed: int
    variant: Variant
    split: Literal["development"] = "development"
    complexity: Complexity
    schedule: tuple[int, ...]
    fixture_sha256: Digest
    spec_sha256: Digest
    expected_sha256: Digest
    observation_sha256: Digest


class Pair(Contract):
    pair_id: Digest
    task_ids: tuple[Digest, ...]
    split: Literal["development"] = "development"


class Manifest(Contract):
    schema_version: Literal["2.0"] = "2.0"
    generator: Literal["policyshift-procedural-2"] = GENERATOR
    config: Config
    split: Literal["development"] = "development"
    qa_state: Literal["not_run"] = "not_run"
    review_status: Literal["review_pending"] = "review_pending"
    task_count: int
    pair_count: int
    files: tuple[FileReceipt, ...]


@dataclass(frozen=True)
class Case:
    spec: Spec
    expected: Expected
    observation: Observation
    task: Task


@dataclass(frozen=True)
class Pack:
    cases: tuple[Case, ...]
    manifest: Manifest
    files: dict[str, bytes]

    @property
    def sha256(self) -> str:
        return digest(self.files[MANIFEST])


def receipts(content: dict[str, bytes]) -> tuple[FileReceipt, ...]:
    return tuple(
        FileReceipt(path=name, sha256=digest(raw), size_bytes=len(raw))
        for name, raw in sorted(content.items())
    )


def load_config(path: Path) -> Config:
    raw = _read(path)
    json.loads(raw, object_pairs_hook=unique_json_keys)
    return Config.model_validate_json(raw)


def pairs_for(cases: tuple[Case, ...]) -> tuple[Pair, ...]:
    groups: dict[str, list[Case]] = {}
    for case in cases:
        groups.setdefault(case.task.pair_id, []).append(case)
    result = []
    for pair_id, group in groups.items():
        if tuple(case.task.variant for case in group) != VARIANTS:
            raise PackError("A procedural pair requires all three variants in canonical order.")
        result.append(Pair(pair_id=pair_id, task_ids=tuple(case.task.task_id for case in group)))
    return tuple(result)


def _case(spec: Spec, content: dict[str, bytes]) -> Case:
    task_id = spec.task_id
    fixture = spec.fixture
    expected = expected_for(spec)
    observation = Session(spec, source="reference").observe()
    spec_raw = _json_line(spec.model_dump(mode="json"))
    expected_raw = _json_line(expected.model_dump(mode="json"))
    agent_raw = _json_line(observation.model_dump(mode="json"))
    content[f"trusted/{task_id}/spec.json"] = spec_raw
    content[f"trusted/{task_id}/expected.json"] = expected_raw
    content[f"agent/tasks/{task_id}.json"] = agent_raw
    task = Task(
        task_id=task_id,
        pair_id=spec.pair_id,
        family=fixture.family,
        scenario=fixture.scenario,
        seed=fixture.seed,
        variant=spec.variant,
        complexity=fixture.complexity,
        schedule=tuple(event.before_action for event in spec.events),
        fixture_sha256=sha256_json(fixture.model_dump(mode="json")),
        spec_sha256=digest(spec_raw),
        expected_sha256=digest(expected_raw),
        observation_sha256=digest(agent_raw),
    )
    content[f"reviewer/tasks/{task_id}.json"] = _json_line(
        {
            "task_id": task_id,
            "pair_id": spec.pair_id,
            "scenario": fixture.scenario,
            "seed": fixture.seed,
            "variant": spec.variant,
            "split": "development",
            "review_status": "review_pending",
            "organization": fixture.organization,
            "instruction": fixture.instruction,
            "complexity": fixture.complexity.model_dump(mode="json"),
            "records": [record.model_dump(mode="json") for record in fixture.records],
            "updates": [event.model_dump(mode="json") for event in spec.events],
            "expected_phases": expected.model_dump(mode="json")["phases"],
        }
    )
    return Case(spec, expected, observation, task)


def reviewer_content(content: dict[str, bytes]) -> dict[str, bytes]:
    return {
        name.removeprefix("reviewer/"): raw
        for name, raw in content.items()
        if name.startswith("reviewer/")
    }


def build(config: Config) -> Pack:
    content = {"agent/action_schema.json": _json_line(ACTIONS.json_schema())}
    cases = tuple(_case(spec, content) for spec in generate(config))
    pairs = pairs_for(cases)
    content["tasks.jsonl"] = b"".join(
        _json_line(case.task.model_dump(mode="json")) for case in cases
    )
    content["pairs.jsonl"] = b"".join(_json_line(pair.model_dump(mode="json")) for pair in pairs)
    content["reviewer/index.json"] = _json_line(
        {
            "release_id": config.release_id,
            "draft": True,
            "review_status": "review_pending",
            "tasks": [item.model_dump(mode="json") for item in receipts(reviewer_content(content))],
        }
    )
    content["dataset_card.md"] = (
        f"# {config.release_id}\n\n"
        f"{len(cases)} synthetic tasks in {len(pairs)} matched development triplets. "
        "The dataset is an offline draft. See the separate automated QA evidence. "
        "Manual review is pending.\n"
    ).encode()
    manifest = Manifest(
        config=config, task_count=len(cases), pair_count=len(pairs), files=receipts(content)
    )
    content[MANIFEST] = _json_line(manifest.model_dump(mode="json"))
    return Pack(cases, manifest, content)


def write(pack: Pack, output: Path) -> None:
    _write_tree(output, pack.files)


def verify(root: Path) -> Pack:
    _reject_alias(root)
    raw = _read(root / MANIFEST)
    json.loads(raw, object_pairs_hook=unique_json_keys)
    declared = Manifest.model_validate_json(raw)
    generated = build(declared.config)
    _inventory(root, set(generated.files))
    for name, expected in generated.files.items():
        if _read(root / name) != expected:
            raise PackError(f"Procedural dataset bytes disagree at {name}.")
    return generated
