"""Freeze the M17 matrix against verified procedural-v2 inputs."""

from collections import defaultdict
from decimal import ROUND_CEILING, Decimal
from importlib.resources import files
from itertools import permutations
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
from policyshift.department_report import Variant
from policyshift.procedural.pack import Case, Pack, pairs_for, verify
from policyshift.procedural.qa import Summary, verify_qa
from policyshift.procedural.spec import VARIANTS, Complexity, digest
from policyshift.research.interface import CANDIDATE, provider_schema
from policyshift.study.plan import Route, Settings

STUDY: Literal["m17-kimi-v1"] = "m17-kimi-v1"
SOURCE_COMMIT = "8a2eaf75ca867fcdceb067065514d16711f835a9"
DATASET_SHA = "1841bfc7b546a2ab8bacfe80fd70812131864ca9288b29fcf4c815dc0bea6f0f"
ROUTE_SHA = "343d4eb68f719184e9285fb1e554a247d3e23905f65ac3285ff94dc8f7c267fe"
ORDER_SEED = 170101
BOOTSTRAP_SEED = 170102
BOOTSTRAP_SAMPLES = 10_000
NO_PROGRESS_WINDOW = 4
type Phase = Literal["A", "B", "C"]
PHASE_SEEDS: tuple[tuple[Phase, tuple[int, ...], Decimal], ...] = (
    ("A", (120307,), Decimal(5)),
    ("B", (120101, 120511), Decimal(15)),
    ("C", (120203, 120401), Decimal(18)),
)
PROFILES = {
    120101: "low",
    120203: "intermediate-a",
    120307: "medium",
    120401: "intermediate-b",
    120511: "high",
}
OVERLAP: dict[int, Literal["M14", "M14.2"]] = {120307: "M14", 120203: "M14.2", 120401: "M14.2"}


class Assignment(Contract):
    assignment_id: Digest
    task_id: Digest
    pair_id: Digest
    family: str
    scenario: str
    seed: int
    profile: str
    complexity: Complexity
    variant: Variant
    repetition: Literal[1] = 1
    phase: Phase
    order_index: int
    block: int
    position: int
    action_cap: Literal[64] = 64
    invalid_action_cap: Literal[3] = 3
    schema_sha256: Digest
    expected_sha256: Digest
    prior_study: Literal["M14", "M14.2"] | None
    model_config_sha256: Digest


class Plan(Contract):
    schema_version: Literal["m17-kimi-v1"] = STUDY
    study_id: Literal["m17-kimi-v1"] = STUDY
    source_commit: str = SOURCE_COMMIT
    design_baseline: str = "964254860677176fd39a498dc7bf641b3ddd6756"
    status: Literal["frozen_offline"] = "frozen_offline"
    review_status: Literal["review_pending"] = "review_pending"
    paid_approved_usd: Literal[0] = 0
    dataset_sha256: Digest
    generated_config_sha256: Digest
    qa_summary_sha256: Digest
    qa_revision: Digest
    qa_receipts: int
    implementation_sha256: Digest
    evaluator: Literal["procedural-oracle-2"] = "procedural-oracle-2"
    evaluator_sha256: Digest
    route: Route
    historical_route_snapshot_sha256: Digest
    settings: Settings
    settings_sha256: Digest
    model_config_sha256: Digest
    action_schema_sha256: Digest
    harness: Literal["structured_progress"] = "structured_progress"
    interface: Literal["m14.2-provenance-v1"] = CANDIDATE
    harness_sha256: Digest
    interface_sha256: Digest
    wire_source_sha256: Digest
    parser_diagnostics: Literal["m14.2-diagnostics-v1"] = "m14.2-diagnostics-v1"
    analysis_rules: Literal["m17-observable-v1"] = "m17-observable-v1"
    order_seed: int = ORDER_SEED
    bootstrap_seed: int = BOOTSTRAP_SEED
    bootstrap_samples: int = BOOTSTRAP_SAMPLES
    no_progress_window: int = NO_PROGRESS_WINDOW
    primary_metric: Literal["strict_reward_restricted_minus_control"] = (
        "strict_reward_restricted_minus_control"
    )
    matching_unit: Literal["scenario_seed_world"] = "scenario_seed_world"
    cap_including_fees_usd: Decimal = Decimal(20)
    minimum_fee_reserve_usd: Decimal = Decimal(2)
    historical_request_reserve_usd: Decimal
    proposed_phase_caps_usd: dict[Phase, Decimal]
    ordered: tuple[Assignment, ...]
    primary_sha256: Digest
    extension_sha256: Digest
    stop_rules: tuple[str, ...] = (
        "provider_failure",
        "unverified_settlement",
        "evidence_mismatch",
        "input_limit",
        "route_or_usage_change",
        "ledger_discrepancy",
        "budget_guard",
        "approval_withdrawal",
    )

    @property
    def sha256(self) -> str:
        return digest(encode(self))


def encode(value: Contract) -> bytes:
    return _json_line(value.model_dump(mode="json"))


def _source(paths: tuple[str, ...]) -> str:
    root = files("policyshift")
    return sha256_json(
        {path: digest(root.joinpath(*path.split("/")).read_bytes()) for path in paths}
    )


def historical_reserve(route: Route, settings: Settings) -> Decimal:
    rates = route.pricing_usd_per_token
    if set(rates) != {"prompt", "completion", "input_cache_read"}:
        raise PackError("Historical price categories are incomplete.")
    input_cost = max(Decimal(rates["prompt"]), Decimal(rates["input_cache_read"]))
    return (
        route.context_tokens * input_cost
        + settings.max_completion_tokens * Decimal(rates["completion"])
    ).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)


def _matrix(pack: Pack, schema: str, model: str) -> tuple[Assignment, ...]:
    if pack.sha256 != DATASET_SHA or len(pack.cases) != 120 or len(pairs_for(pack.cases)) != 40:
        raise PackError("M17 requires the exact verified 120-task development pack.")
    worlds: dict[tuple[str, int], dict[Variant, Case]] = defaultdict(dict)
    families: dict[str, set[str]] = defaultdict(set)
    for case in pack.cases:
        task = case.task
        families[task.family].add(task.scenario)
        world = worlds[task.scenario, task.seed]
        if task.variant in world:
            raise PackError("Duplicate variant in a frozen world.")
        world[task.variant] = case
    if len(families) != 4 or any(len(names) != 2 for names in families.values()):
        raise PackError("Each of the four frozen families requires two scenarios.")
    rng = Random(ORDER_SEED)
    cycle = list(permutations(VARIANTS))
    rng.shuffle(cycle)
    assignments: list[Assignment] = []
    block = 0
    for phase, seeds, _ in PHASE_SEEDS:
        family_order = sorted(families)
        rng.shuffle(family_order)
        scenarios = {family: rng.sample(sorted(families[family]), 2) for family in family_order}
        for round_index in range(2):
            for family_index, family in enumerate(family_order):
                scenario = scenarios[family][round_index]
                ordered_seeds = seeds if (family_index + round_index) % 2 == 0 else seeds[::-1]
                for seed in ordered_seeds:
                    world = worlds[scenario, seed]
                    if (
                        set(world) != set(VARIANTS)
                        or len({c.task.pair_id for c in world.values()}) != 1
                    ):
                        raise PackError("The frozen world lacks a matched triplet.")
                    for position, variant in enumerate(cycle[block % len(cycle)], 1):
                        task = world[variant].task
                        assignments.append(
                            Assignment(
                                assignment_id=sha256_json(
                                    [STUDY, pack.sha256, task.task_id, model, 1]
                                ),
                                task_id=task.task_id,
                                pair_id=task.pair_id,
                                family=family,
                                scenario=scenario,
                                seed=seed,
                                profile=PROFILES[seed],
                                complexity=task.complexity,
                                variant=variant,
                                phase=phase,
                                order_index=len(assignments) + 1,
                                block=block + 1,
                                position=position,
                                schema_sha256=schema,
                                expected_sha256=task.expected_sha256,
                                prior_study=OVERLAP.get(seed)
                                if scenario == "field_minimisation"
                                else None,
                                model_config_sha256=model,
                            )
                        )
                    block += 1
    if len({row.assignment_id for row in assignments}) != 120 or len(assignments) != 120:
        raise PackError("M17 selection does not contain 120 unique assignments.")
    return tuple(assignments)


def build_plan(pack: Pack, qa: Summary, qa_sha: str, historical: bytes) -> Plan:
    if digest(historical) != ROUTE_SHA:
        raise PackError("The historical route snapshot identity disagrees with M14.")
    if qa.dataset_sha256 != pack.sha256 or qa.status != "passed" or qa.counts["passed"] != 1560:
        raise PackError("The full procedural automated QA gate must pass.")
    implementation = files("policyshift.m17")
    impl_sha = sha256_json(
        {x.name: digest(x.read_bytes()) for x in implementation.iterdir() if x.name.endswith(".py")}
    )
    route = Route.model_validate_json(historical)
    settings = Settings()
    harness = _source(("study/harness.py",))
    interface = _source(("research/interface.py",))
    wire = _source(
        (
            "study/wire.py",
            "study/harness.py",
            "research/interface.py",
            "research/diagnostics.py",
            "procedural/runtime.py",
            "procedural/reference.py",
        )
    )
    schema = sha256_json(provider_schema(CANDIDATE))
    model = sha256_json(
        [
            route.model_dump(mode="json"),
            settings.model_dump(mode="json"),
            harness,
            interface,
            schema,
        ]
    )
    rows = _matrix(pack, schema, model)
    return Plan(
        dataset_sha256=pack.sha256,
        generated_config_sha256=sha256_json(pack.manifest.config.model_dump(mode="json")),
        qa_summary_sha256=qa_sha,
        qa_revision=qa.qa_revision,
        qa_receipts=1560,
        implementation_sha256=impl_sha,
        evaluator_sha256=_source(
            ("procedural/oracle.py", "procedural/runtime.py", "procedural/spec.py")
        ),
        route=route,
        historical_route_snapshot_sha256=ROUTE_SHA,
        settings=settings,
        settings_sha256=digest(encode(settings)),
        model_config_sha256=model,
        action_schema_sha256=schema,
        harness_sha256=harness,
        interface_sha256=interface,
        wire_source_sha256=wire,
        historical_request_reserve_usd=historical_reserve(route, settings),
        proposed_phase_caps_usd={phase: cap for phase, _, cap in PHASE_SEEDS},
        ordered=rows,
        primary_sha256=sha256_json(
            [row.model_dump(mode="json") for row in rows if row.phase != "C"]
        ),
        extension_sha256=sha256_json(
            [row.model_dump(mode="json") for row in rows if row.phase == "C"]
        ),
    )


def load_inputs(dataset: Path, qa: Path, route: Path) -> tuple[Plan, dict[str, Case]]:
    pack = verify(dataset)
    summary = verify_qa(dataset, qa)
    raw_summary = _read(qa / "qa_summary.json")
    if raw_summary != encode(summary):
        raise PackError("The retained QA summary differs from verified bytes.")
    plan = build_plan(pack, summary, digest(raw_summary), _read(route))
    return plan, {case.task.task_id: case for case in pack.cases}


def documents(plan: Plan) -> dict[str, bytes]:
    return {"plan.json": encode(plan), "SHA256SUMS": f"{plan.sha256}  plan.json\n".encode()}


def freeze(plan: Plan, output: Path) -> None:
    _reject_alias(output.parent)
    _write_tree(output, documents(plan))


def verify_plan(plan: Plan, root: Path) -> None:
    _reject_alias(root)
    expected = documents(plan)
    _inventory(root, set(expected))
    if any(_read(root / name) != raw for name, raw in expected.items()):
        raise PackError(
            "The M17 plan differs from its verified datasets, evidence or implementation."
        )
