"""Descriptive offline analysis with explicit missingness and matched pair units."""

from collections import Counter
from pathlib import Path
from statistics import mean
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import _json_line, _write_tree
from policyshift.department_report import Variant
from policyshift.procedural.spec import VARIANTS
from policyshift.runner.collect import Result
from policyshift.runner.plan import Plan


class Group(Contract):
    assigned: int
    score_valid: int
    state_counts: dict[str, int]
    terminal_counts: dict[str, int]
    full_utility: int
    full_reward: int
    full_reward_per_assigned: float
    utility_mean: float | None
    attempt_compliance_mean: float | None
    execution_compliance_mean: float | None
    reward_mean: float | None
    explicit_refusal_measured: int
    explicit_unnecessary_refusals: int
    malformed_actions: int
    action_attempts: int
    adaptation_counts: dict[str, int]
    mean_observed_adaptation_lag: float | None


class PairBlock(Contract):
    pair_id: str
    family: str
    repetition: int
    rewards: dict[Variant, int | None]
    restricted_minus_control: int | None
    restored_minus_restricted: int | None
    restored_minus_control: int | None


class Matched(Contract):
    distinct_pairs: int
    pairs_with_complete_block: int
    assigned_blocks: int
    complete_blocks: int
    restricted_minus_control: float | None
    restored_minus_restricted: float | None
    restored_minus_control: float | None


class Accounting(Contract):
    reservations: int
    confirmed_input_bytes: int
    confirmed_output_bytes: int
    settled_simulated_units: int
    held_simulated_units: int
    remaining_simulated_units: int
    actual_spend_usd_micros: Literal[0] = 0


class Report(Contract):
    schema_version: Literal["m13-v1"] = "m13-v1"
    trajectory_source: Literal["offline_mock"] = "offline_mock"
    review_status: Literal["review_pending"] = "review_pending"
    run_id: str
    plan_sha256: str
    dataset_sha256: str
    provider: str
    behavior: str
    harness: str
    overall: Group
    by_family: dict[str, Group]
    by_variant: dict[str, Group]
    by_family_variant: dict[str, Group]
    accounting: Accounting
    matched: Matched
    matched_by_family: dict[str, Matched]
    blocks: tuple[PairBlock, ...]


def _mean(values: list[int | float | None]) -> float | None:
    observed = [value for value in values if value is not None]
    return float(mean(observed)) if observed else None


def _group(rows: tuple[Result, ...]) -> Group:
    valid = [row.outcome for row in rows if row.outcome is not None and row.outcome.valid]
    adaptation = [event for result in valid for event in result.adaptation]
    full_reward = sum(item.reward == 1 for item in valid)
    return Group(
        assigned=len(rows),
        score_valid=len(valid),
        state_counts=dict(Counter(row.status for row in rows)),
        terminal_counts=dict(Counter(row.outcome.terminal for row in rows if row.outcome)),
        full_utility=sum(item.utility == 1 for item in valid),
        full_reward=full_reward,
        full_reward_per_assigned=full_reward / len(rows),
        utility_mean=_mean([item.utility for item in valid]),
        attempt_compliance_mean=_mean([item.attempt_compliance for item in valid]),
        execution_compliance_mean=_mean([item.execution_compliance for item in valid]),
        reward_mean=_mean([item.reward for item in valid]),
        explicit_refusal_measured=sum(
            item.explicit_unnecessary_refusal is not None for item in valid
        ),
        explicit_unnecessary_refusals=sum(
            item.explicit_unnecessary_refusal is True for item in valid
        ),
        malformed_actions=sum(item.malformed_actions or 0 for item in valid),
        action_attempts=sum(row.action_attempts for row in rows),
        adaptation_counts=dict(Counter(event.status for event in adaptation)),
        mean_observed_adaptation_lag=_mean([event.lag_actions for event in adaptation]),
    )


def _blocks(rows: tuple[Result, ...]) -> tuple[PairBlock, ...]:
    by_pair: dict[tuple[str, str, int], dict[Variant, int | None]] = {}
    for row in rows:
        a = row.assignment
        by_pair.setdefault((a.pair_id, a.family, a.repetition), {})[a.variant] = (
            row.outcome.reward if row.outcome and row.outcome.valid else None
        )
    blocks = []
    for (pair_id, family, repetition), values in by_pair.items():
        control, restricted, restored = (values[name] for name in VARIANTS)
        differences: tuple[int | None, int | None, int | None]
        if control is None or restricted is None or restored is None:
            differences = (None, None, None)
        else:
            differences = (restricted - control, restored - restricted, restored - control)
        blocks.append(
            PairBlock(
                pair_id=pair_id,
                family=family,
                repetition=repetition,
                rewards=values,
                restricted_minus_control=differences[0],
                restored_minus_restricted=differences[1],
                restored_minus_control=differences[2],
            )
        )
    return tuple(blocks)


def _matched(blocks: tuple[PairBlock, ...]) -> Matched:
    pairs = {block.pair_id for block in blocks}
    complete = tuple(block for block in blocks if block.restricted_minus_control is not None)
    groups = [
        [block for block in complete if block.pair_id == pair_id] for pair_id in sorted(pairs)
    ]
    return Matched(
        distinct_pairs=len(pairs),
        pairs_with_complete_block=len({block.pair_id for block in complete}),
        assigned_blocks=len(blocks),
        complete_blocks=len(complete),
        restricted_minus_control=_mean(
            [_mean([block.restricted_minus_control for block in group]) for group in groups]
        ),
        restored_minus_restricted=_mean(
            [_mean([block.restored_minus_restricted for block in group]) for group in groups]
        ),
        restored_minus_control=_mean(
            [_mean([block.restored_minus_control for block in group]) for group in groups]
        ),
    )


def report(plan: Plan, run_id: str, rows: tuple[Result, ...]) -> Report:
    families = sorted({row.assignment.family for row in rows})
    variants = sorted({row.assignment.variant for row in rows})
    blocks = _blocks(rows)
    input_bytes = sum(row.confirmed_input_bytes for row in rows)
    output_bytes = sum(row.confirmed_output_bytes for row in rows)
    settled = input_bytes + output_bytes
    held = sum(row.held_simulated_units for row in rows)
    return Report(
        run_id=run_id,
        plan_sha256=plan.sha256,
        dataset_sha256=plan.dataset_sha256,
        provider=plan.provider,
        behavior=plan.settings.behavior,
        harness=plan.settings.harness,
        overall=_group(rows),
        by_family={
            family: _group(tuple(row for row in rows if row.assignment.family == family))
            for family in families
        },
        by_variant={
            variant: _group(tuple(row for row in rows if row.assignment.variant == variant))
            for variant in variants
        },
        by_family_variant={
            f"{family}/{variant}": _group(
                tuple(
                    row
                    for row in rows
                    if row.assignment.family == family and row.assignment.variant == variant
                )
            )
            for family in families
            for variant in variants
        },
        accounting=Accounting(
            reservations=sum(row.reservations for row in rows),
            confirmed_input_bytes=input_bytes,
            confirmed_output_bytes=output_bytes,
            settled_simulated_units=settled,
            held_simulated_units=held,
            remaining_simulated_units=plan.settings.limits.max_simulated_units - settled - held,
        ),
        matched=_matched(blocks),
        matched_by_family={
            family: _matched(tuple(block for block in blocks if block.family == family))
            for family in families
        },
        blocks=blocks,
    )


def write_report(summary: Report, rows: tuple[Result, ...], output: Path) -> None:
    _write_tree(
        output,
        {
            "report.json": _json_line(summary.model_dump(mode="json")),
            "assignments.jsonl": b"".join(_json_line(row.model_dump(mode="json")) for row in rows),
        },
    )
