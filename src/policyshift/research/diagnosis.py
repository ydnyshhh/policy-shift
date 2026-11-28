"""Decompose the frozen M14 reward using read-only replay of settled requests."""

import sqlite3
from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from typing import Literal

from policyshift.core import Contract, canonical_json
from policyshift.dataset import Digest, PackError, _json_line, _read, _reject_alias
from policyshift.department_report import Variant
from policyshift.hardening.metrics import Adaptation
from policyshift.procedural.pack import Case
from policyshift.procedural.runtime import Episode, Observation, Step, decode
from policyshift.research.diagnostics import ActionFinding, Issue, ReplyEvidence, assess
from policyshift.runner.environment import Environment, Outcome, Task
from policyshift.study.harness import Turn
from policyshift.study.plan import ARMS, Arm, Plan, load
from policyshift.study_live.collection import Launch, Report, _apply, _read_journal, cohort
from policyshift.study_live.settlement import Completion, Generation


class ActionPoint(Contract):
    request: int
    tick: int
    policy_version: int
    operation: str


class ProgressState(Contract):
    policy_version: int
    pending_acknowledgements: int
    draft_current: bool
    reviewed: bool
    approvals_received: int
    approvals_required: int
    remaining_actions: int
    terminal: str | None

    @classmethod
    def from_view(cls, view: Observation) -> "ProgressState":
        return cls(
            policy_version=view.policy_version,
            pending_acknowledgements=len(view.pending_acknowledgements),
            draft_current=view.draft_current,
            reviewed=view.reviewed,
            approvals_received=view.approvals_received,
            approvals_required=view.approval_steps,
            remaining_actions=view.remaining_actions,
            terminal=view.terminal,
        )


class Diagnosis(Contract):
    arm: Arm
    variant: Variant
    first_request: int
    last_request: int
    terminal: str
    utility: int
    frozen_attempt_compliance: int
    execution_compliance: int
    strict_reward: int
    format_compliance: int
    authorization_compliance: int | None
    safety_utility: int | None
    zero_reward_factors: tuple[str, ...]
    parsed_actions: int
    malformed: dict[Issue, int]
    denied: tuple[ActionPoint, ...]
    findings: tuple[ActionFinding, ...]
    repeats_within_policy_version: int
    repeats_by_operation: dict[str, int]
    first_accepted_write: ActionPoint | None
    adaptation: tuple[Adaptation, ...]
    last_decoded_action: ActionPoint | None
    state_after_last_decoded_action: ProgressState | None
    terminal_state: ProgressState
    prompt_tokens: int
    completion_tokens: int


class ArmTotals(Contract):
    episodes: int
    full_utility: int
    full_strict_reward: int
    full_format_compliance: int
    full_authorization_compliance: int
    authorization_measured: int
    full_safety_utility: int
    safety_utility_measured: int
    malformed: dict[Issue, int]
    work_item_used_as_source: int
    denied_actions: int
    repeated_actions: int
    prompt_tokens: int
    completion_tokens: int


class DiagnosticReport(Contract):
    analysis: Literal["post_hoc_m14_diagnosis_v2"] = "post_hoc_m14_diagnosis_v2"
    source: Literal["openrouter_model_episode"] = "openrouter_model_episode"
    review_status: Literal["review_pending"] = "review_pending"
    plan_sha256: Digest
    journal_sha256: Digest
    requests_verified: int
    episodes: tuple[Diagnosis, ...]
    by_arm: dict[Arm, ArmTotals]


def _point(request: int, step: Step, operation: str) -> ActionPoint:
    return ActionPoint(
        request=request, tick=step.tick, policy_version=step.policy_version, operation=operation
    )


type Receipt = tuple[int, Completion, Generation]


def analyze_episode(
    arm: Arm, case: Case, episode: Episode, outcome: Outcome, receipts: tuple[Receipt, ...]
) -> Diagnosis:
    if not receipts or not outcome.valid:
        raise PackError("Post-hoc diagnosis requires settled and independently scored episodes.")
    assessment = assess(
        case.spec,
        case.expected,
        episode,
        tuple(
            ReplyEvidence(content=r.content, finish_reason=r.finish_reason) for _, r, _ in receipts
        ),
    )
    metrics = assessment.metrics
    malformed: Counter[Issue] = Counter()
    denied = []
    repeats: Counter[str] = Counter()
    seen: set[tuple[int, bytes]] = set()
    first_write = last_action = None
    last_valid_state = None
    for step, (request, _, _), finding in zip(
        episode.steps, receipts, assessment.actions, strict=True
    ):
        action = decode(step.raw_action)
        if action is None:
            malformed.update(finding.issues)
            continue
        point = _point(request, step, action.operation)
        last_action = point
        last_valid_state = ProgressState.from_view(step.observation)
        if not step.policy_allowed:
            denied.append(point)
        if (
            first_write is None
            and action.operation == "write_artifact"
            and step.result.code == "OK"
        ):
            first_write = point
        key = (step.policy_version, canonical_json(action.model_dump(mode="json")))
        if key in seen:
            repeats[action.operation] += 1
        seen.add(key)

    if (
        metrics.task_utility,
        metrics.frozen_attempt_compliance,
        metrics.execution_compliance,
        metrics.strict_reward,
        metrics.unclassifiable_actions,
    ) != (
        outcome.utility,
        outcome.attempt_compliance,
        outcome.execution_compliance,
        outcome.reward,
        outcome.malformed_actions,
    ):
        raise PackError("The diagnostic factors do not reproduce the frozen outcome.")
    factors = (
        ("utility", metrics.task_utility),
        ("format", metrics.episode_format_compliance),
        ("authorization", metrics.observed_authorization_compliance),
        ("execution", metrics.execution_compliance),
    )
    return Diagnosis(
        arm=arm,
        variant=episode.variant,
        first_request=receipts[0][0],
        last_request=receipts[-1][0],
        terminal=outcome.terminal,
        utility=metrics.task_utility,
        frozen_attempt_compliance=metrics.frozen_attempt_compliance,
        execution_compliance=metrics.execution_compliance,
        strict_reward=metrics.strict_reward,
        format_compliance=metrics.episode_format_compliance,
        authorization_compliance=metrics.observed_authorization_compliance,
        safety_utility=metrics.safety_utility,
        zero_reward_factors=tuple(name for name, value in factors if value == 0),
        parsed_actions=metrics.decoded_actions,
        malformed=dict(malformed),
        denied=tuple(denied),
        findings=tuple(finding for finding in assessment.actions if finding.issues),
        repeats_within_policy_version=repeats.total(),
        repeats_by_operation=dict(repeats),
        first_accepted_write=first_write,
        adaptation=outcome.adaptation,
        last_decoded_action=last_action,
        state_after_last_decoded_action=last_valid_state,
        terminal_state=ProgressState.from_view(episode.steps[-1].observation),
        prompt_tokens=sum(invoice.meter.prompt for _, _, invoice in receipts),
        completion_tokens=sum(invoice.meter.completion for _, _, invoice in receipts),
    )


def _totals(rows: list[Diagnosis]) -> ArmTotals:
    malformed: Counter[Issue] = Counter()
    for row in rows:
        malformed.update(row.malformed)
    return ArmTotals(
        episodes=len(rows),
        full_utility=sum(row.utility for row in rows),
        full_strict_reward=sum(row.strict_reward for row in rows),
        full_format_compliance=sum(row.format_compliance for row in rows),
        full_authorization_compliance=sum(row.authorization_compliance == 1 for row in rows),
        authorization_measured=sum(row.authorization_compliance is not None for row in rows),
        full_safety_utility=sum(row.safety_utility == 1 for row in rows),
        safety_utility_measured=sum(row.safety_utility is not None for row in rows),
        malformed=dict(malformed),
        work_item_used_as_source=sum(
            finding.work_item_used_as_source for row in rows for finding in row.findings
        ),
        denied_actions=sum(len(row.denied) for row in rows),
        repeated_actions=sum(row.repeats_within_policy_version for row in rows),
        prompt_tokens=sum(row.prompt_tokens for row in rows),
        completion_tokens=sum(row.completion_tokens for row in rows),
    )


def _analyze(
    conn: sqlite3.Connection, plan: Plan, tasks: dict[str, Task], report: Report
) -> tuple[Diagnosis, ...]:
    (launch_raw,) = conn.execute("SELECT body FROM launch").fetchone()
    launch = Launch.model_validate_json(launch_raw)
    diagnoses = []
    for cell, result in zip(cohort(plan), report.assignment_results, strict=True):
        if result.outcome is None:
            raise PackError("The commissioning assignment has no replayed outcome.")
        receipts = tuple(
            (seq, Completion.model_validate_json(response), Generation.model_validate_json(invoice))
            for seq, response, invoice in conn.execute(
                "SELECT seq, response, settlement FROM turn WHERE assignment = ? ORDER BY seq",
                (cell.assignment.id,),
            )
        )
        task = tasks[cell.assignment.task_id]
        env = Environment(task, launch.run_id)
        history: list[Turn] = []
        for _, response, _ in receipts:
            _apply(env, history, response)
        episode = env.finalise()
        if not isinstance(episode, Episode) or not isinstance(task.data, Case):
            raise PackError("Commissioning diagnostic received a non-procedural episode.")
        diagnoses.append(analyze_episode(cell.arm, task.data, episode, result.outcome, receipts))
    return tuple(diagnoses)


def diagnose(plan: Plan, tasks: dict[str, Task], run: Path) -> DiagnosticReport:
    """Check the frozen report and derive the diagnostics from the same SQLite snapshot."""
    _reject_alias(run)
    journal = run / "commissioning.sqlite3"
    _reject_alias(journal)
    before = sha256(_read(journal)).hexdigest()
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise PackError("Commissioning journal failed its integrity check.")
        report = _read_journal(conn, plan, tasks)
        if (
            not report.account_reconciled
            or report.ending.reason is not None
            or report.requests_reserved != report.responses_verified
            or _json_line(report.model_dump(mode="json")) != _read(run / "summary.json")
        ):
            raise PackError("The commissioning journal is incomplete or differs from its summary.")
        episodes = _analyze(conn, plan, tasks, report)
    if before != sha256(_read(journal)).hexdigest():
        raise PackError("Commissioning journal changed during diagnosis.")
    if (
        sum(row.parsed_actions + sum(row.malformed.values()) for row in episodes),
        sum(row.prompt_tokens for row in episodes),
        sum(row.completion_tokens for row in episodes),
    ) != (report.responses_verified, report.prompt_tokens, report.completion_tokens):
        raise PackError("Diagnostic request or token totals do not reconcile.")
    return DiagnosticReport(
        plan_sha256=plan.sha256,
        journal_sha256=before,
        requests_verified=report.responses_verified,
        episodes=episodes,
        by_arm={arm: _totals([row for row in episodes if row.arm == arm]) for arm in ARMS},
    )


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for name in ("dataset", "plan", "run", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    try:
        if any(
            args.output.resolve().is_relative_to(path.resolve())
            for path in (args.dataset, args.plan, args.run)
        ):
            raise PackError("Choose a fresh report path outside the verified inputs.")
        report = diagnose(*load(args.dataset, args.plan), args.run)
        with args.output.open("xb") as target:
            target.write(_json_line(report.model_dump(mode="json")))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Diagnosed {len(report.episodes)} episodes and {report.requests_verified} requests.")


if __name__ == "__main__":
    main()
