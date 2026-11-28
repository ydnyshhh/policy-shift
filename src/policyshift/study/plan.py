"""Freeze a counterbalanced, QA-qualified matrix and historical planning envelope."""

from decimal import ROUND_CEILING, Decimal
from importlib.resources import files
from pathlib import Path
from random import Random
from typing import Literal

from policyshift.core import Contract, sha256_json
from policyshift.dataset import (
    Digest,
    PackError,
    _inventory,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
)
from policyshift.procedural.qa import verify_qa
from policyshift.procedural.spec import VARIANTS, digest
from policyshift.qa_models import GATES
from policyshift.runner.environment import Task, load_tasks
from policyshift.runner.plan import Assignment, Qualification, _source, read_json

type Arm = Literal["minimal", "history", "structured_progress"]
ARMS: tuple[Arm, ...] = ("minimal", "history", "structured_progress")
SCENARIOS = ("field_minimisation", "department_report", "change_request", "scope_revision")
SEED = 120307
ORDER_SEED: Literal[141207] = 141207


class Route(Contract):
    retrieved_date: Literal["2026-11-28"]
    catalog_url: str
    zero_data_retention_catalog_url: str
    model: Literal["moonshotai/kimi-k3"]
    provider_slug: Literal["wafer/us"]
    upstream_model: Literal["moonshotai/kimi-k3-20260715"]
    context_tokens: Literal[1048576]
    endpoint_completion_limit: int
    ready: Literal[True]
    structured_outputs: Literal[True]
    zero_data_retention: Literal[True]
    pricing_usd_per_token: dict[str, str]


class Settings(Contract):
    endpoint: Literal["https://openrouter.ai/api/v1/chat/completions"] = (
        "https://openrouter.ai/api/v1/chat/completions"
    )
    temperature: Literal[0] = 0
    top_p: Literal[1] = 1
    reasoning_effort: Literal["low"] = "low"
    max_completion_tokens: Literal[2048] = 2048
    max_body_bytes: Literal[524288] = 524288
    request_timeout_seconds: Literal[60] = 60
    minimum_start_interval_seconds: Literal[4] = 4
    retries: Literal[0] = 0
    fallback: Literal[False] = False
    zero_data_retention: Literal[True] = True


class Cell(Contract):
    assignment: Assignment
    arm: Arm
    arm_position: Literal[1, 2, 3]
    stage: Literal["commissioning", "remaining"]


class Budget(Contract):
    approved_usd_micros: Literal[0] = 0
    proposed_commissioning_cap_usd_micros: Literal[12000000] = 12_000_000
    historical_reserve_per_request_usd_micros: int
    historical_commissioning_envelope_usd_micros: int
    historical_full_envelope_usd_micros: int
    currency: Literal["USD"] = "USD"
    before_tax: Literal[True] = True


class Plan(Contract):
    schema_version: Literal["m14-v1"] = "m14-v1"
    status: Literal["frozen_offline"] = "frozen_offline"
    approval_status: Literal["pending"] = "pending"
    review_status: Literal["review_pending"] = "review_pending"
    dataset_sha256: Digest
    qualification: Qualification
    source_sha256: Digest
    action_schema_sha256: Digest
    route: Route
    route_sha256: Digest
    settings: Settings
    order_seed: Literal[141207] = ORDER_SEED
    assignments: tuple[Cell, ...]
    budget: Budget
    evaluator: Literal["procedural-oracle-2"] = "procedural-oracle-2"
    primary: Literal["structured_progress_minus_minimal_reward"] = (
        "structured_progress_minus_minimal_reward"
    )
    comparison_unit: Literal["complete_world"] = "complete_world"
    stop_on: tuple[str, ...] = (
        "provider_failure",
        "unknown_settlement",
        "unverified_usage",
        "input_or_spend_guard",
        "replay_failure",
        "approval_withdrawn",
    )

    @property
    def sha256(self) -> str:
        return digest(_json_line(self.model_dump(mode="json")))


def _study_source() -> str:
    return sha256_json(
        {
            "runner": _source(),
            "study": {
                path.name: digest(path.read_bytes())
                for path in files("policyshift.study").iterdir()
                if path.name.endswith(".py")
            },
            "schema_adapter": digest(
                files("policyshift.smoke").joinpath("kimi_v3.py").read_bytes()
            ),
        }
    )


def _matrix(dataset_hash: str, tasks: tuple[Task, ...]) -> tuple[Cell, ...]:
    rng = Random(ORDER_SEED)
    remaining = list(SCENARIOS[1:])
    rng.shuffle(remaining)
    cells = []
    for scenario in (SCENARIOS[0], *remaining):
        group = tuple(task for task in tasks if (task.scenario, task.seed) == (scenario, SEED))
        if (
            tuple(task.variant for task in group) != VARIANTS
            or len({t.pair_id for t in group}) != 1
        ):
            raise PackError(f"Study selection {scenario}/{SEED} requires a complete triplet.")
        arms = rng.sample(ARMS, len(ARMS))
        variants = rng.sample(group, len(group))
        for position in (1, 2, 3):
            for offset, task in enumerate(variants):
                arm = arms[(position - 1 + offset) % len(arms)]
                cells.append(
                    Cell(
                        assignment=Assignment(
                            id=sha256_json(["m14-v1", dataset_hash, task.task_id, arm, 1]),
                            task_id=task.task_id,
                            pair_id=task.pair_id,
                            family=task.family,
                            scenario=task.scenario,
                            seed=task.seed,
                            variant=task.variant,
                            repetition=1,
                            action_cap=task.spec.max_actions,
                            action_schema_sha256=sha256_json(task.schema),
                        ),
                        arm=arm,
                        arm_position=position,
                        stage="commissioning" if scenario == SCENARIOS[0] else "remaining",
                    )
                )
    if len({cell.assignment.family for cell in cells}) != 4:
        raise PackError("The study requires one world from each workflow family.")
    return tuple(cells)


def _build(
    dataset_hash: str, tasks: tuple[Task, ...], qualification: Qualification, raw_route: bytes
) -> Plan:
    from policyshift.study.wire import response_schema

    route = Route.model_validate_json(raw_route)
    if (
        route.pricing_usd_per_token
        != {
            "prompt": "0.000000276",
            "completion": "0.0000096",
            "input_cache_read": "0.00000013",
        }
        or route.endpoint_completion_limit < Settings().max_completion_tokens
    ):
        raise PackError("The route does not match the historical planning baseline.")
    assignments = _matrix(dataset_hash, tasks)
    settings = Settings()
    price = route.pricing_usd_per_token
    reservation = int(
        (
            (
                Decimal(price["prompt"]) * route.context_tokens
                + Decimal(price["completion"]) * settings.max_completion_tokens
            )
            * 1_000_000
        ).to_integral_value(rounding=ROUND_CEILING)
    )
    initial = sum(
        cell.assignment.action_cap for cell in assignments if cell.stage == "commissioning"
    )
    full = sum(cell.assignment.action_cap for cell in assignments)
    return Plan(
        dataset_sha256=dataset_hash,
        qualification=qualification,
        source_sha256=_study_source(),
        action_schema_sha256=sha256_json(response_schema()),
        route=route,
        route_sha256=digest(raw_route),
        settings=settings,
        assignments=assignments,
        budget=Budget(
            historical_reserve_per_request_usd_micros=reservation,
            historical_commissioning_envelope_usd_micros=reservation * initial,
            historical_full_envelope_usd_micros=reservation * full,
        ),
    )


def _qualification(dataset: Path, qa: Path) -> Qualification:
    summary = verify_qa(dataset, qa)
    return Qualification(
        summary_sha256=digest(_json_line(summary.model_dump(mode="json"))),
        receipts_passed=summary.counts["passed"],
    )


def freeze(dataset: Path, qa: Path, route: Path, output: Path) -> Plan:
    dataset_sha256, tasks = load_tasks(dataset, "procedural")
    raw_route = read_json(route)
    plan = _build(dataset_sha256, tasks, _qualification(dataset, qa), raw_route)
    _write_tree(
        output,
        {
            "study.json": _json_line(plan.model_dump(mode="json")),
            "historical-route.json": raw_route,
            "SHA256SUMS": (
                f"{plan.sha256}  study.json\n{plan.route_sha256}  historical-route.json\n"
            ).encode(),
        },
    )
    return plan


def load(dataset: Path, frozen: Path, qa: Path | None = None) -> tuple[Plan, dict[str, Task]]:
    _reject_alias(frozen)
    _inventory(frozen, {"study.json", "historical-route.json", "SHA256SUMS"})
    raw = read_json(frozen / "study.json")
    route = read_json(frozen / "historical-route.json")
    plan = Plan.model_validate_json(raw)
    dataset_sha256, tasks = load_tasks(dataset, "procedural")
    qualification = _qualification(dataset, qa) if qa is not None else plan.qualification
    if (
        _build(dataset_sha256, tasks, qualification, route) != plan
        or plan.qualification.receipts_passed != len(tasks) * len(GATES)
        or raw != _json_line(plan.model_dump(mode="json"))
        or _read(frozen / "SHA256SUMS")
        != (f"{plan.sha256}  study.json\n{plan.route_sha256}  historical-route.json\n").encode()
    ):
        raise PackError("The frozen study disagrees with its source, assignments, or evidence.")
    return plan, {task.task_id: task for task in tasks}
