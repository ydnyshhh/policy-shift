"""Freeze, build and reproduce the local post-hoc M17.1 analysis."""

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Literal

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _inventory, _json_line, _read, _write_tree
from policyshift.m17.analysis import table
from policyshift.m17.phase_a.behaviour import LOOP, RULES, VERSION, EpisodeAnalysis, analyse_episode
from policyshift.m17.phase_a.evidence import (
    JOURNAL_SHA,
    PROPOSAL_SHA,
    RECEIPT_SHA,
    RECOVERED,
    SUMMARY_SHA,
    Evidence,
    SourceFile,
    inventory,
    verified,
)
from policyshift.m17.phase_a.figures import VARIANTS, figures
from policyshift.m17.plan import encode
from policyshift.procedural.spec import digest

OUTPUT = Path("artifacts/m17/phase-a-analysis-v1")
FROZEN = Path("artifacts/m17/phase-a-analysis-v1-freeze")
SOURCE: Literal["openrouter_model_episode"] = "openrouter_model_episode"
LIMITATIONS = (
    "Eight matched worlds with 24 medium-profile development episodes on one route and harness.",
    "Identical terminal rewards create a ceiling. New behavioural comparisons are post-hoc.",
    "Actions are measured within episodes. The matched unit is the scenario-seed world.",
    "Policy changes can bundle authorisation, work-item requirements and computation.",
    "The harness resets exposed progress across versions. Earlier reads can be useful again.",
    "The public request establishes availability at that decision. Model attention is unmeasured.",
    "Observed authorisation applies to decoded actions. Refusal motives are unmeasured.",
    "Scheduled-event censoring and risk counts are descriptive.",
    "Provider response and receipt lookup timing are measured separately from episode wall time.",
    "Per-dispatch lookup counts exclude later recovery lookups and collector downtime.",
    "No paid Phase B or optional profile results were collected in this analysis.",
)

METRICS: dict[str, str] = {
    "utility": "utility",
    "strict_reward": "reward",
    "frozen_attempt_compliance": "attempt_compliance",
    "execution_compliance": "execution_compliance",
}
PROFILE_METRICS = (
    "logical_actions",
    "physical_requests",
    "settled_usd",
    "prompt_tokens",
    "billed_completion_tokens",
    "cached_prompt_tokens",
    "reasoning_tokens",
    "response_latency_ms",
    "first_write_tick",
    "first_complete_tick",
    "meaningful_revisions",
    "distinct_useful_reads",
    "exact_repeats",
    "loop_windows",
    "format_valid_share",
    "observed_authorisation",
)

type Row = dict[str, object]


class Freeze(Contract):
    analysis_version: str = VERSION
    metric_provenance: Literal["post_hoc"] = "post_hoc"
    trajectory_source: Literal["openrouter_model_episode"] = SOURCE
    review_status: Literal["review_pending"] = "review_pending"
    no_progress_actions: Literal[4] = LOOP
    rules: dict[str, str]
    code_sha256: Digest
    source_inventory_sha256: Digest
    journal_sha256: Digest = JOURNAL_SHA
    summary_sha256: Digest = SUMMARY_SHA
    recovery_proof_sha256: Digest = RECEIPT_SHA
    launch_proposal_sha256: Digest = PROPOSAL_SHA
    paid_calls: Literal[0] = 0
    new_spend_usd: Literal[0] = 0


def _code() -> tuple[Path, ...]:
    m17 = Path("src/policyshift/m17")
    code = [
        *sorted((m17 / "phase_a").glob("*.py")),
        *(m17 / filename for filename in ("analysis.py", "behaviour.py", "journal.py", "plan.py")),
        *sorted(Path("src/policyshift/m17_live").glob("*.py")),
        Path("src/policyshift/procedural/oracle.py"),
        Path("src/policyshift/procedural/runtime.py"),
        Path("src/policyshift/study/harness.py"),
        Path("src/policyshift/research/diagnostics.py"),
    ]
    return tuple(code)


def _freeze(records: tuple[SourceFile, ...]) -> dict[str, bytes]:
    sources = _json_line([row.model_dump(mode="json") for row in records])
    hashes = {row.path: row.sha256 for row in records if row.role == "code"}
    frozen = Freeze(
        rules=RULES, code_sha256=digest(_json_line(hashes)), source_inventory_sha256=digest(sources)
    )
    return {"analysis_manifest.json": encode(frozen), "source_inventory.json": sources}


def _csv(rows: list[Row], fields: tuple[str, ...] | None = None) -> bytes:
    return table(rows, fields if fields is not None else tuple(rows[0]) if rows else ())


def _jsonl(rows: Iterable[Contract]) -> bytes:
    return b"".join(encode(row) for row in rows)


def _ratio(num: int, denom: int) -> float | None:
    return num / denom if denom else None


def _ratio_usd(num: Decimal, denom: int) -> str | None:
    return str(num / denom) if denom else None


def _group(dimension: str, key: str, rows: list[EpisodeAnalysis]) -> Row:
    episodes = [row.episode for row in rows]
    scored = [row for row in episodes if row.frozen_score and row.frozen_score.valid]
    actions = sum(e.logical_actions for e in episodes)
    decoded = sum(e.decoded_actions for e in episodes)
    allowed = sum(e.allowed_actions for e in episodes)
    format_rates = [e.format_valid_share for e in episodes if e.format_valid_share is not None]
    scores = {
        label: sum(int(getattr(e.frozen_score, field) or 0) for e in scored)
        for label, field in METRICS.items()
    }
    money = sum((e.settled_usd for e in episodes), Decimal(0))
    windows = [w for row in rows for w in row.windows]
    observed = [w.latency_actions for w in windows if w.latency_actions is not None]
    denominator_fields = (
        "prompt_tokens",
        "billed_completion_tokens",
        "cached_prompt_tokens",
        "reasoning_tokens",
        "first_write_tick",
        "first_complete_tick",
        "all_public_facts_to_complete_actions",
    )
    measured: Row = {}
    for field in denominator_fields:
        values = [int(value) for e in episodes if (value := getattr(e, field)) is not None]
        measured[f"{field}_observed_episodes"] = len(values)
        measured[f"{field}_total"] = sum(values) if values else None
        measured[f"{field}_median"] = median(values) if values else None
    return {
        "dimension": dimension,
        "group": key,
        "assigned": len(episodes),
        "scored": len(scored),
        "terminal": sum(e.terminal_reason is not None for e in episodes),
        "missing_scores": len(episodes) - len(scored),
        "physical_requests": sum(e.physical_requests for e in episodes),
        "logical_actions": actions,
        "decoded_actions": decoded,
        "allowed_actions": allowed,
        "denied_actions": decoded - allowed,
        "unclassifiable_actions": actions - decoded,
        "format_micro": _ratio(decoded, actions),
        "format_macro": sum(format_rates) / len(format_rates) if format_rates else None,
        "format_macro_episodes": len(format_rates),
        "observed_authorisation": _ratio(allowed, decoded),
        **scores,
        "settled_usd": str(money),
        "held_usd": str(sum((e.outstanding_hold_usd for e in episodes), Decimal(0))),
        "cost_per_utility_success_usd": _ratio_usd(money, scores["utility"]),
        "cost_per_strict_success_usd": _ratio_usd(money, scores["strict_reward"]),
        "cancelled": sum(e.cancelled for e in episodes),
        "successful_reads": sum(e.successful_reads for e in episodes),
        "distinct_useful_reads": sum(e.distinct_useful_reads for e in episodes),
        "accepted_writes": sum(e.accepted_writes for e in episodes),
        "failed_writes": sum(e.failed_writes for e in episodes),
        "meaningful_revisions": sum(e.meaningful_revisions for e in episodes),
        "exact_repeats": sum(e.exact_repeats for e in episodes),
        "loop_windows": sum(e.loop_windows for e in episodes),
        "response_latency_ms": sum(e.response_latency_ms or 0 for e in episodes)
        if any(e.response_latency_ms is not None for e in episodes)
        else None,
        "response_latency_observed_actions": sum(e.response_latency_observed for e in episodes),
        "retained_lookup_attempts": sum(e.lookup_attempts_retained for e in episodes),
        "meaningful_windows": sum(w.kind != "reaffirmation" for w in windows),
        "reaffirmations": sum(w.status == "reaffirmation" for w in windows),
        "adaptation_observed": len(observed),
        "adaptation_median_actions": median(observed) if observed else None,
        "right_censored_windows": sum(w.status == "right_censored" for w in windows),
        "undelivered_windows": sum(w.status == "undelivered" for w in windows),
        "unmeasured_windows": sum(w.status == "unmeasured" for w in windows),
        "zero_exposure_windows": sum(w.status == "zero_exposure" for w in windows),
        **measured,
    }


def _groups(episodes: tuple[EpisodeAnalysis, ...]) -> list[Row]:
    grouped: dict[tuple[str, str], list[EpisodeAnalysis]] = defaultdict(list)
    for row in episodes:
        a = row.episode.assignment
        for group in (
            ("all", "all"),
            ("scenario", a.scenario),
            ("family", a.family),
            ("variant", a.variant),
            ("profile", a.profile),
        ):
            grouped[group].append(row)
    return [_group(*key, value) for key, value in sorted(grouped.items())]


def _number(row: EpisodeAnalysis | None, metric: str) -> Decimal | None:
    if row is None:
        return None
    e = row.episode
    if metric in METRICS:
        value = getattr(e.frozen_score, METRICS[metric]) if e.frozen_score else None
    elif metric == "response_latency_ms" and e.response_latency_observed != e.logical_actions:
        return None
    else:
        value = getattr(e, metric)
    return Decimal(str(value)) if value is not None else None


def _contrasts(episodes: tuple[EpisodeAnalysis, ...]) -> tuple[list[Row], list[Row]]:
    grouped: dict[str, dict[str, EpisodeAnalysis]] = defaultdict(dict)
    for row in episodes:
        a = row.episode.assignment
        if a.variant in grouped[a.pair_id]:
            raise PackError("The analysis requires one assignment per world and variant.")
        grouped[a.pair_id][a.variant] = row
    rows: list[Row] = []
    values: dict[tuple[str, str, str], list[Decimal | None]] = defaultdict(list)
    for world, variants in sorted(grouped.items()):
        a = next(iter(variants.values())).episode.assignment
        complete = set(variants) == set(VARIANTS) and all(
            e.episode.frozen_score and e.episode.frozen_score.valid for e in variants.values()
        )
        for metric in (*METRICS, *PROFILE_METRICS):
            raw = {v: _number(variants.get(v), metric) for v in VARIANTS}
            for left, right in (
                ("restricted", "control"),
                ("restored", "restricted"),
                ("restored", "control"),
            ):
                name = f"{left}_minus_{right}"
                lhs, rhs = raw[left], raw[right]
                difference = lhs - rhs if lhs is not None and rhs is not None else None
                rows.append(
                    {
                        "pair_id": world,
                        "scenario": a.scenario,
                        "seed": a.seed,
                        "family": a.family,
                        "profile": a.profile,
                        "metric": metric,
                        "contrast": name,
                        "complete_triplet": complete,
                        **{
                            v: str(value) if value is not None else None for v, value in raw.items()
                        },
                        "difference": str(difference) if difference is not None else None,
                    }
                )
                values[metric, name, "all_worlds"].append(difference)
                if complete:
                    values[metric, name, "complete_triplets"].append(difference)
    contrasts = []
    for (metric, name, subset), nums in sorted(values.items()):
        measured = [num for num in nums if num is not None]
        contrasts.append(
            {
                "metric": metric,
                "contrast": name,
                "subset": subset,
                "worlds": len(nums),
                "observed": len(measured),
                "missing": len(nums) - len(measured),
                "mean": str(sum(measured, Decimal(0)) / len(measured)) if measured else None,
                "median": str(median(measured)) if measured else None,
                "minimum": str(min(measured)) if measured else None,
                "maximum": str(max(measured)) if measured else None,
            }
        )
    return rows, contrasts


def _exposure(episodes: tuple[EpisodeAnalysis, ...]) -> list[Row]:
    offsets: dict[int, Counter[str]] = defaultdict(Counter)
    for episode in episodes:
        for w in episode.windows:
            first, last = w.first_eligible_tick, w.last_eligible_tick
            if w.kind == "reaffirmation" or first is None or last is None:
                continue
            for row in episode.actions[first - 1 : last]:
                target = offsets[row.tick - first]
                target["exposed"] += 1
                target["at_risk"] += w.qualifying_tick is None or row.tick <= w.qualifying_tick
                target["progress"] += row.substantive_progress
                target["diagnostic_actions"] += bool(row.labels)
                target["qualifying"] += row.tick == w.qualifying_tick
                target["censored"] += row.tick == last and w.status == "right_censored"
    return [
        {
            "offset": offset,
            **{
                metric: counts[metric]
                for metric in (
                    "exposed",
                    "at_risk",
                    "progress",
                    "diagnostic_actions",
                    "qualifying",
                    "censored",
                )
            },
        }
        for offset, counts in sorted(offsets.items())
    ]


def _examples(episodes: tuple[EpisodeAnalysis, ...]) -> list[Row]:
    shortest = min(
        episodes, key=lambda e: (e.episode.logical_actions, e.episode.assignment.order_index)
    )
    longest = min(
        episodes, key=lambda e: (-e.episode.logical_actions, e.episode.assignment.order_index)
    )
    examples: list[Row] = []
    for label, e in (("fewest_actions", shortest), ("most_actions", longest)):
        examples.append(
            {
                "selection": label,
                "assignment": e.episode.assignment.model_dump(mode="json"),
                "logical_actions": e.episode.logical_actions,
                "first_write_tick": e.episode.first_write_tick,
                "windows": [w.model_dump(mode="json") for w in e.windows],
                "terminal_evidence": e.actions[-1].pointer.model_dump(mode="json"),
            }
        )
    return examples


def _episode_csv(row: EpisodeAnalysis) -> Row:
    e, a = row.episode, row.episode.assignment
    nested = {
        "assignment",
        "frozen_score",
        "operations",
        "behaviour_counts",
        "policy_windows",
        "missing_measurements",
    }
    return {
        "assignment_id": a.assignment_id,
        "task_id": a.task_id,
        "pair_id": a.pair_id,
        "order_index": a.order_index,
        "scenario": a.scenario,
        "family": a.family,
        "variant": a.variant,
        "seed": a.seed,
        "profile": a.profile,
        **{
            metric: getattr(e.frozen_score, field) if e.frozen_score else None
            for metric, field in METRICS.items()
        },
        **e.model_dump(mode="json", exclude=nested),
        "operations": _json_line(e.operations).decode().strip(),
        "behaviour_counts": _json_line(e.behaviour_counts).decode().strip(),
        "missing_measurements": " ".join(e.missing_measurements),
    }


def _analyse(evidence: Evidence, frozen: dict[str, bytes]) -> dict[str, bytes]:
    plan, report = evidence.plan, evidence.report
    episodes = tuple(
        analyse_episode(
            plan,
            trace,
            evidence.cases[trace.assignment.task_id],
            evidence.physical,
            evidence.run_id,
        )
        for trace in report.trace
    )
    if (
        sum(e.episode.logical_actions for e in episodes) != report.logical_actions
        or sum((e.episode.settled_usd for e in episodes), Decimal(0)) != report.settled_usd
    ):
        raise PackError("The analysis differs from the verified trajectory or cost total.")
    groups = _groups(episodes)
    matched, contrasts = _contrasts(episodes)
    exposure = _exposure(episodes)
    windows = tuple(w for e in episodes for w in e.windows)
    coverage: list[Row] = [
        {
            "profile": profile,
            "planned": sum(a.profile == profile for a in plan.ordered),
            "completed": len(episodes) if profile == "medium" else None,
            "status": "scored" if profile == "medium" else "not_run",
        }
        for profile in ("low", "medium", "high")
    ]
    verification = {
        "summary_sha256": SUMMARY_SHA,
        "summary_byte_parity": True,
        "journal_sha256": JOURNAL_SHA,
        "recovered_physical_requests": sorted(RECOVERED),
        "physical_requests": report.dispatch_markers,
        "logical_actions": report.logical_actions,
        "unique_settled_generations": len(evidence.physical),
        "plan_sha256": plan.sha256,
        "dataset_sha256": plan.dataset_sha256,
        "qa_summary_sha256": plan.qa_summary_sha256,
        "frozen_settings_sha256": plan.settings_sha256,
        "evaluator_sha256": plan.evaluator_sha256,
        "outside_account_usage_usd": str(evidence.outside_account_usage_usd),
        "outside_initial_preflight_usd": str(evidence.outside_initial_preflight_usd),
        "dedicated_resume_key_usage_usd": str(evidence.launch_key_usage_usd),
        "resumed_segment_usd": str(evidence.resumed_usd),
        "settled_usd": str(report.settled_usd),
        "held_usd": str(report.held_usd),
        "source_inventory_before_sha256": digest(frozen["source_inventory.json"]),
        "source_inventory_after_sha256": digest(frozen["source_inventory.json"]),
        "was_verified_read_only": True,
        "paid_calls": 0,
        "new_spend_usd": 0,
    }
    metrics = {
        "analysis_version": VERSION,
        "metric_provenance": "post_hoc",
        "trajectory_source": SOURCE,
        "review_status": "review_pending",
        "analysis_manifest_sha256": digest(frozen["analysis_manifest.json"]),
        "frozen_model": plan.route.model,
        "frozen_upstream_model": plan.route.upstream_model,
        "frozen_provider_route": plan.route.provider_slug,
        "harness": plan.harness,
        "interface": plan.interface,
        "evaluator": plan.evaluator,
        "frozen_primary_metric": plan.primary_metric,
        "matching_unit": plan.matching_unit,
        "coverage": coverage,
        "groups": groups,
        "contrasts": contrasts,
        "window_statuses": dict(Counter(w.status for w in windows)),
        "window_kinds": dict(Counter(w.kind for w in windows)),
        "behaviour_counts": dict(Counter(f.code for e in episodes for f in e.findings)),
        "representative_cases": _examples(episodes),
        "limitations": list(LIMITATIONS),
    }
    rows = [
        {
            **w.model_dump(mode="json", exclude={"evidence", "attempted_operations"}),
            "attempted_operations": _json_line(w.attempted_operations).decode().strip(),
            "scenario": e.episode.assignment.scenario,
            "family": e.episode.assignment.family,
            "variant": e.episode.assignment.variant,
        }
        for e in episodes
        for w in e.windows
    ]
    progress = [
        {
            "assignment_id": a.assignment_id,
            "tick": a.tick,
            "version": a.policy_version,
            "correct_before": len(a.correct_before),
            "correct_after_action": len(a.correct_after_action),
            "required_items": a.required_items,
            "next_policy_version": a.next_policy_version,
            "current_after_update": a.draft_current_after_update,
            "covered_after_update": len(a.covered_after_update),
            "public_facts": list(a.public_read_facts),
            "revision": a.meaningful_revision,
            "payload_sha256": a.pointer.request_sha256,
        }
        for e in episodes
        for a in e.actions
    ]
    files = {
        **frozen,
        "verification.json": _json_line(verification),
        "metrics.json": _json_line(metrics),
        "episodes.jsonl": _jsonl(e.episode for e in episodes),
        "actions.jsonl": _jsonl(a for e in episodes for a in e.actions),
        "policy_windows.jsonl": _jsonl(windows),
        "progress.jsonl": b"".join(_json_line(row) for row in progress),
        "behaviour_findings.jsonl": _jsonl(f for e in episodes for f in e.findings),
        "episode_metrics.csv": _csv([_episode_csv(row) for row in episodes]),
        "adaptation_windows.csv": _csv(rows),
        "matched_worlds.csv": _csv(matched),
        "matched_contrasts.csv": _csv(contrasts),
        "event_exposure.csv": _csv(exposure),
        "coverage.csv": _csv(coverage),
        "limitations.md": (
            "# M17.1 analysis limitations\n\n" + "\n".join(f"- {x}" for x in LIMITATIONS) + "\n"
        ).encode(),
        **{
            f"{name}_metrics.csv": _csv([row for row in groups if row["dimension"] == name])
            for name in ("scenario", "family", "variant", "profile")
        },
        **figures(episodes, exposure, coverage),
    }
    files["SHA256SUMS"] = "".join(
        f"{digest(raw)}  {path}\n" for path, raw in sorted(files.items())
    ).encode()
    return files


def _compare(root: Path, expected: Mapping[str, bytes]) -> None:
    _inventory(root, set(expected))
    for path, raw in expected.items():
        if _read(root / path) != raw:
            raise PackError(f"Offline output did not reproduce {path}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("freeze", "build", "verify"))
    parser.add_argument("--freeze", type=Path, default=FROZEN)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    try:
        records = inventory(_code())
        frozen = _freeze(records)
        if args.mode == "freeze":
            _write_tree(args.freeze, frozen)
            manifest_sha = digest(frozen["analysis_manifest.json"])
            print(f"Frozen post-hoc rules and {len(records)} inputs · {manifest_sha}")
            return 0
        _compare(args.freeze, frozen)
        result = _analyse(verified(), frozen)
        if inventory(_code()) != records:
            raise PackError("An input changed during analysis. No output was written.")
        if args.mode == "build":
            _write_tree(args.output, result)
        else:
            _compare(args.output, result)
        print(f"{args.mode} · 24 verified episodes · 567 actions · {len(result)} files")
        return 0
    except (OSError, ValueError, ArithmeticError) as exc:
        parser.exit(1, f"M17.1 analysis blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
