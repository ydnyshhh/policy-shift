"""Deterministic, synthetic-only analysis of independently replayed M17 evidence."""

import csv
import io
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from random import Random
from statistics import fmean
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _write_tree
from policyshift.m17.behaviour import EpisodeRow, episode
from policyshift.m17.journal import Report
from policyshift.m17.plan import Plan, encode
from policyshift.procedural.pack import Case
from policyshift.procedural.spec import digest


class Rate(Contract):
    numerator: float
    denominator: int

    @property
    def value(self) -> float | None:
        return self.numerator / self.denominator if self.denominator else None


class Group(Contract):
    dimension: str
    key: str
    assigned: int
    started: int
    terminal: int
    scored: int
    missing: int
    statuses: dict[str, int]
    reservations: int
    requests: int
    responses: int
    lookups: int
    cancellations: int
    allowed: int
    denied: int
    unclassifiable: int
    settled_usd: Decimal
    held_usd: Decimal
    tokens: dict[str, int | None]
    token_evidence_episodes: dict[str, int]
    rates: dict[str, Rate]
    cost_per_utility_success: Decimal | None
    cost_per_strict_success: Decimal | None


class Pair(Contract):
    world: Digest
    scenario: str
    seed: int
    history_overlap: bool
    complete_triplet: bool
    difference: float | None


class Contrast(Contract):
    cohort: Literal["core", "extension"]
    subset: Literal["all", "complete_triplets", "exclude_prior_overlap"]
    metric: str
    left: str
    right: str
    eligible: int
    complete: int
    missing: int
    estimate: float | None
    descriptive_interval: tuple[float, float] | None
    pairs: tuple[Pair, ...]


class Exposure(Contract):
    kind: str
    offset: int
    exposed: int
    failures: int
    at_risk: int
    adapted: int
    censored: int


class Analysis(Contract):
    schema_version: Literal["m17-analysis-1"] = "m17-analysis-1"
    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    review_status: Literal["review_pending"] = "review_pending"
    paid_calls: Literal[0] = 0
    plan_sha256: Digest
    replay_sha256: Digest
    journal_sha256: Digest
    rules: str
    model_config_sha256: Digest
    bootstrap_seed: int
    bootstrap_samples: int
    episodes: tuple[EpisodeRow, ...]
    groups: tuple[Group, ...]
    contrasts: tuple[Contrast, ...]
    exposures: tuple[Exposure, ...]
    transitions: dict[str, int]
    failure_counts: dict[str, int]
    zero_reward_factors: dict[str, int]
    window_statuses: dict[str, int]
    limitations: tuple[str, ...] = (
        "Every observed episode is a synthetic QA fixture. Real model coverage is zero.",
        "Procedural v2 is a development set. Profiles change several factors together.",
        "Regional reconciliation changes scope and arithmetic together.",
        "Scope restoration can restore a recipe under a retained identifier.",
        "Intervals are descriptive scenario-stratified resamples of observed world differences.",
        "Costs, token meters and latency are simulated. No explicit refusal reason is available.",
    )


def _scores(rows: list[EpisodeRow], field: str) -> list[int]:
    return [
        value
        for row in rows
        if row.score is not None and (value := getattr(row.score, field)) is not None
    ]


def _group(dimension: str, key: str, rows: list[EpisodeRow]) -> Group:
    allowed = sum(row.allowed for row in rows)
    denied = sum(row.denied for row in rows)
    malformed = sum(row.unclassifiable for row in rows)
    decoded = allowed + denied
    logical = decoded + malformed
    scored = sum(row.score is not None for row in rows)
    valid_rates = [(row.allowed + row.denied) / row.logical for row in rows if row.logical]
    utility = sum(_scores(rows, "utility"))
    strict = sum(_scores(rows, "reward"))
    settled = sum((row.settled_usd for row in rows), Decimal(0))
    recovery = [window for row in rows for window in row.windows if window.kind == "restoration"]
    measured = [item.restored_complete for item in recovery if item.restored_complete is not None]
    token_lists = {
        name: [value for row in rows if (value := getattr(row, f"{name}_tokens")) is not None]
        for name in ("prompt", "completion", "cached", "reasoning")
    }
    successful = [row for row in rows if row.score and row.score.utility]
    return Group(
        dimension=dimension,
        key=key,
        assigned=len(rows),
        started=sum(row.dispatched > 0 for row in rows),
        terminal=sum(row.terminal is not None for row in rows),
        scored=scored,
        missing=len(rows) - scored,
        statuses=dict(Counter(row.status for row in rows)),
        reservations=sum(row.physical_reservations for row in rows),
        requests=sum(row.dispatched for row in rows),
        responses=sum(row.delivered_physical_responses for row in rows),
        lookups=sum(row.settlement_lookups for row in rows),
        cancellations=sum(row.cancelled for row in rows),
        allowed=allowed,
        denied=denied,
        unclassifiable=malformed,
        settled_usd=settled,
        held_usd=sum((row.held_usd for row in rows), Decimal(0)),
        tokens={key: sum(values) if values else None for key, values in token_lists.items()},
        token_evidence_episodes={key: len(values) for key, values in token_lists.items()},
        rates={
            "utility": Rate(numerator=utility, denominator=scored),
            "strict_reward": Rate(numerator=strict, denominator=scored),
            "execution_compliance": Rate(
                numerator=sum(_scores(rows, "execution_compliance")), denominator=scored
            ),
            "format_micro": Rate(numerator=decoded, denominator=logical),
            "format_macro": Rate(numerator=sum(valid_rates), denominator=len(valid_rates)),
            "observed_authorisation": Rate(numerator=allowed, denominator=decoded),
            "unclassifiable": Rate(numerator=malformed, denominator=logical),
            "recovery": Rate(numerator=sum(measured), denominator=len(measured)),
            "restoration_delivered": Rate(
                numerator=sum(x.status != "undelivered" for x in recovery),
                denominator=len(recovery),
            ),
            "restoration_scored": Rate(
                numerator=len(measured),
                denominator=sum(x.status != "undelivered" for x in recovery),
            ),
            "actions_per_utility_success": Rate(
                numerator=sum(row.logical for row in successful), denominator=len(successful)
            ),
        },
        cost_per_utility_success=settled / utility if utility else None,
        cost_per_strict_success=settled / strict if strict else None,
    )


def _metric(row: EpisodeRow, field: str) -> float | None:
    if row.score is None:
        return None
    if field == "format":
        return (row.allowed + row.denied) / row.logical if row.logical else None
    if field == "observed_authorisation":
        return row.allowed / (row.allowed + row.denied) if row.allowed + row.denied else None
    value: int | None = row.score.reward if field == "strict_reward" else row.score.utility
    return None if value is None else float(value)


def _interval(plan: Plan, pairs: list[Pair]) -> tuple[float, float] | None:
    buckets: dict[str, list[float]] = defaultdict(list)
    for row in pairs:
        if row.difference is not None:
            buckets[row.scenario].append(row.difference)
    if sum(map(len, buckets.values())) < 2:
        return None
    rng = Random(plan.bootstrap_seed)
    values = sorted(
        fmean(rng.choice(bucket) for bucket in buckets.values() for _ in bucket)
        for _ in range(plan.bootstrap_samples)
    )
    return values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]


def _matched(plan: Plan, episodes: tuple[EpisodeRow, ...]) -> tuple[Contrast, ...]:
    result = []
    cohorts: tuple[Literal["core", "extension"], ...] = ("core", "extension")
    subsets: tuple[Literal["all", "complete_triplets", "exclude_prior_overlap"], ...] = (
        "all",
        "complete_triplets",
        "exclude_prior_overlap",
    )
    for cohort in cohorts:
        worlds: dict[str, dict[str, EpisodeRow]] = defaultdict(dict)
        for row in episodes:
            if (row.assignment.phase == "C") == (cohort == "extension"):
                worlds[row.assignment.pair_id][row.assignment.variant] = row
        for left, right in (
            ("restricted", "control"),
            ("restored", "restricted"),
            ("restored", "control"),
        ):
            for metric in ("strict_reward", "utility", "format", "observed_authorisation"):
                pairs = []
                for world, members in sorted(worlds.items()):
                    assignment = members[left].assignment
                    one, two = _metric(members[left], metric), _metric(members[right], metric)
                    pairs.append(
                        Pair(
                            world=world,
                            scenario=assignment.scenario,
                            seed=assignment.seed,
                            history_overlap=any(
                                r.assignment.prior_study is not None for r in members.values()
                            ),
                            complete_triplet=all(
                                _metric(r, metric) is not None for r in members.values()
                            ),
                            difference=one - two if one is not None and two is not None else None,
                        )
                    )
                for subset in subsets:
                    retained = [
                        p
                        for p in pairs
                        if subset == "all"
                        or (subset == "complete_triplets" and p.complete_triplet)
                        or (subset == "exclude_prior_overlap" and not p.history_overlap)
                    ]
                    measured = [p.difference for p in retained if p.difference is not None]
                    result.append(
                        Contrast(
                            cohort=cohort,
                            subset=subset,
                            metric=metric,
                            left=left,
                            right=right,
                            eligible=len(retained),
                            complete=len(measured),
                            missing=len(retained) - len(measured),
                            estimate=fmean(measured) if measured else None,
                            descriptive_interval=_interval(plan, retained)
                            if cohort == "core" and subset == "all"
                            else None,
                            pairs=tuple(retained),
                        )
                    )
    return tuple(result)


def analyse(plan: Plan, replay: Report, cases: dict[str, Case]) -> Analysis:
    if (
        replay.plan_sha256 != plan.sha256
        or tuple(t.assignment for t in replay.trace) != plan.ordered
    ):
        raise PackError("Analysis requires the exact M17 replay and frozen matrix.")
    episodes = tuple(
        episode(plan, trace, cases[trace.assignment.task_id]) for trace in replay.trace
    )
    grouped: dict[tuple[str, str], list[EpisodeRow]] = defaultdict(list)
    timing: dict[tuple[str, int], Counter[str]] = defaultdict(Counter)
    workflow: Counter[str] = Counter()
    for row in episodes:
        assignment = row.assignment
        for dimension, key in (
            ("all", "all"),
            ("cohort", "extension" if assignment.phase == "C" else "core"),
            ("phase", assignment.phase),
            ("family", assignment.family),
            ("scenario", assignment.scenario),
            ("profile", assignment.profile),
            ("variant", assignment.variant),
            ("scenario_profile", f"{assignment.scenario}/{assignment.profile}"),
            ("world", assignment.pair_id),
        ):
            grouped[dimension, key].append(row)
        workflow.update(
            f"{before} → {after}" for before, after in zip(("initial", *row.workflow), row.workflow)
        )
        failures = {
            f.tick
            for f in row.findings
            if f.code
            in (
                "malformed_response",
                "explicit_authorisation_denial",
                "incorrect_source_provenance",
                "incorrect_calculation",
                "premature_review",
                "premature_submission",
                "approval_prerequisite_failure",
            )
        }
        for window in row.windows:
            if window.first_tick is None or window.last_tick is None:
                continue
            for tick in range(window.first_tick, window.last_tick + 1):
                cell = timing[window.kind, tick - window.first_tick]
                cell["exposed"] += 1
                cell["failures"] += tick in failures
                if window.status in ("observed", "right_censored"):
                    cell["at_risk"] += (
                        window.qualifying_tick is None or tick <= window.qualifying_tick
                    )
                    cell["adapted"] += tick == window.qualifying_tick
                    cell["censored"] += (
                        window.status == "right_censored" and tick == window.last_tick
                    )
    groups = tuple(
        _group(dimension, key, value) for (dimension, key), value in sorted(grouped.items())
    )
    overall = groups[0]
    if overall.settled_usd != replay.settled_usd or overall.held_usd != replay.held_usd:
        raise PackError("Episode accounting disagrees with the journal.")
    return Analysis(
        plan_sha256=plan.sha256,
        replay_sha256=digest(encode(replay)),
        journal_sha256=replay.journal_sha256,
        rules=plan.analysis_rules,
        model_config_sha256=plan.model_config_sha256,
        bootstrap_seed=plan.bootstrap_seed,
        bootstrap_samples=plan.bootstrap_samples,
        episodes=episodes,
        groups=groups,
        contrasts=_matched(plan, episodes),
        exposures=tuple(
            Exposure(
                kind=kind,
                offset=offset,
                **{x: counts[x] for x in ("exposed", "failures", "at_risk", "adapted", "censored")},
            )
            for (kind, offset), counts in sorted(timing.items())
        ),
        transitions=dict(workflow),
        failure_counts=dict(Counter(f.code for e in episodes for f in e.findings)),
        zero_reward_factors=dict(
            Counter(factor for row in episodes for factor in row.zero_factors)
        ),
        window_statuses=dict(Counter(window.status for e in episodes for window in e.windows)),
    )


def table(rows: Sequence[Mapping[str, object]], columns: tuple[str, ...]) -> bytes:
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, list(columns), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def write_analysis(result: Analysis, output: Path) -> None:
    episodes = [
        {
            "assignment": row.assignment.assignment_id,
            "phase": row.assignment.phase,
            "family": row.assignment.family,
            "scenario": row.assignment.scenario,
            "seed": row.assignment.seed,
            "variant": row.assignment.variant,
            "status": row.status,
            "utility": row.score.utility if row.score else None,
            "strict_reward": row.score.reward if row.score else None,
            "logical": row.logical,
            "allowed": row.allowed,
            "denied": row.denied,
            "unclassifiable": row.unclassifiable,
            "settled_usd": row.settled_usd,
            "held_usd": row.held_usd,
        }
        for row in result.episodes
    ]
    windows = [
        {
            "assignment": row.assignment.assignment_id,
            **window.model_dump(mode="json", exclude={"approval_stages"}),
        }
        for row in result.episodes
        for window in row.windows
    ]
    contrasts = [
        c.model_dump(mode="json", exclude={"pairs", "descriptive_interval"})
        for c in result.contrasts
    ]
    groups = [
        {
            "dimension": g.dimension,
            "key": g.key,
            "assigned": g.assigned,
            "started": g.started,
            "scored": g.scored,
            "missing": g.missing,
            "settled_usd": g.settled_usd,
            "held_usd": g.held_usd,
            **{k: rate.value for k, rate in g.rates.items()},
        }
        for g in result.groups
    ]
    _write_tree(
        output,
        {
            "analysis.json": encode(result),
            "assignments.jsonl": b"".join(encode(row) for row in result.episodes),
            **{
                f"{name}.csv": table(rows, tuple(rows[0]))
                for name, rows in (
                    ("assignments", episodes),
                    ("adaptation", windows),
                    ("contrasts", contrasts),
                    ("groups", groups),
                )
            },
        },
    )
