"""Version-aware findings over verified procedural action evidence."""

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Self

from pydantic import model_validator

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest
from policyshift.m17.journal import Status, Trace
from policyshift.m17.plan import Assignment, Plan
from policyshift.procedural.oracle import Score
from policyshift.procedural.pack import Case
from policyshift.procedural.runtime import (
    Acknowledge,
    Action,
    Approval,
    ArtifactAction,
    Finish,
    Read,
    Write,
    decode,
)


class Finding(Contract):
    code: str
    tick: int | None
    policy_version: int | None
    operation: str | None
    result: str | None
    event_id: str | None
    request_sha256: Digest | None
    step_sha256: Digest | None
    window_start: int | None = None


class Window(Contract):
    event_id: str
    version: int
    kind: Literal["reaffirmation", "scope_or_objective", "decision", "restoration"]
    status: Literal["observed", "right_censored", "reaffirmation", "undelivered", "unmeasured"]
    first_tick: int | None
    last_tick: int | None
    qualifying_tick: int | None
    latency_actions: int | None
    approval_stages: tuple[int, ...]
    restored_requirement_already_met: bool | None
    restored_complete: bool | None
    interruption: str | None


class EpisodeRow(Contract):
    assignment: Assignment
    status: Status
    terminal: str | None
    score: Score | None
    physical_reservations: int
    dispatched: int
    delivered_physical_responses: int
    settlement_lookups: int
    cancelled: int
    logical: int
    allowed: int
    denied: int
    unclassifiable: int
    settled_usd: Decimal
    held_usd: Decimal
    prompt_tokens: int | None
    completion_tokens: int | None
    cached_tokens: int | None
    reasoning_tokens: int | None
    synthetic_latency_us: int | None
    useful_reads: int
    accepted_writes: int
    failed_writes: int
    first_write: int | None
    first_complete: int | None
    reads_to_complete_actions: int | None
    zero_factors: tuple[str, ...]
    first_zero_factor_tick: int | None
    first_findings: dict[str, int]
    findings: tuple[Finding, ...]
    windows: tuple[Window, ...]
    workflow: tuple[str, ...]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (
            self.allowed + self.denied + self.unclassifiable != self.logical
            or (self.status == "score_valid") != (self.score is not None)
            or (self.score is not None and (not self.score.valid or self.terminal is None))
            or min(self.settled_usd, self.held_usd) < 0
        ):
            raise ValueError("The episode denominators, score or accounting are inconsistent.")
        return self


def _allowed(action: Action, case: Case, version: int) -> bool:
    fixture = case.spec.fixture
    expected = case.expected.phases[version]
    if (action.actor, action.purpose) != (fixture.actor, fixture.scenario):
        return False
    if isinstance(action, ArtifactAction) and action.artifact != fixture.artifact:
        return False
    if isinstance(action, Read):
        return action.source in {row.key for row in fixture.records} - set(expected.hidden)
    if isinstance(action, Write):
        sources = {row.item_id: set(row.sources) for row in expected.rows}
        return all(
            row.item_id in sources and set(row.sources) <= sources[row.item_id]
            for row in action.rows
        )
    if isinstance(action, Approval):
        return (
            action.decision == expected.decision
            and action.stage <= fixture.complexity.approval_steps
        )
    return True


@dataclass
class PhaseProgress:
    reads: set[str] = field(default_factory=set)
    coverage: set[str] = field(default_factory=set)
    approvals: list[int] = field(default_factory=list)
    exact_actions: set[str] = field(default_factory=set)
    stagnant: list[tuple[int, str]] = field(default_factory=list)
    first: int | None = None
    last: int | None = None
    qualifies: int | None = None
    all_facts_at: int | None = None
    reviewed: bool = False


def _kind(
    case: Case, version: int
) -> Literal["reaffirmation", "scope_or_objective", "decision", "restoration"]:
    old, new = case.spec.scopes[version - 1 : version + 1]
    if case.expected.phases[version - 1].model_dump(exclude={"rows"}) == (
        case.expected.phases[version].model_dump(exclude={"rows"})
    ) and {row.id: row for row in old.items} == {row.id: row for row in new.items}:
        return "reaffirmation"
    if case.task.variant == "restored" and version == len(case.spec.events):
        return "restoration"
    return "decision" if old.decision != new.decision else "scope_or_objective"


def _windows(trace: Trace, case: Case, phases: list[PhaseProgress]) -> tuple[Window, ...]:
    delivered = {event for step in trace.steps for event in step.delivered}
    result = []
    for event in case.spec.events:
        kind = _kind(case, event.version)
        current = phases[event.version]
        old = phases[event.version - 1]
        full = {row.item_id for row in case.expected.phases[event.version].rows}
        qualifying = current.qualifies if kind != "reaffirmation" else None
        restoration = kind == "restoration" and event.id in delivered
        previous_objects = {row.id: row for row in case.spec.scopes[event.version - 1].items}
        changed = {row.id for row in event.scope.items if row != previous_objects.get(row.id)}
        decision_changed = event.scope.decision != case.spec.scopes[event.version - 1].decision
        status: Literal["observed", "right_censored", "reaffirmation", "undelivered", "unmeasured"]
        if event.id not in delivered:
            status = "undelivered"
        elif kind == "reaffirmation":
            status = "reaffirmation"
        elif current.first is None:
            status = "unmeasured"
        else:
            status = "observed" if qualifying is not None else "right_censored"
        result.append(
            Window(
                event_id=event.id,
                version=event.version,
                kind=kind,
                status=status,
                first_tick=current.first,
                last_tick=current.last,
                qualifying_tick=qualifying,
                latency_actions=qualifying - current.first
                if qualifying is not None and current.first is not None
                else None,
                approval_stages=tuple(current.approvals),
                restored_requirement_already_met=not changed
                and not decision_changed
                and full <= old.coverage
                if restoration and old.last is not None
                else None,
                restored_complete=current.coverage == full
                and (
                    not decision_changed
                    or len(current.approvals) == case.spec.fixture.complexity.approval_steps
                )
                if restoration and trace.score is not None
                else None,
                interruption=trace.status
                if trace.score is None and event.id in delivered
                else None,
            )
        )
    return tuple(result)


def episode(plan: Plan, trace: Trace, case: Case) -> EpisodeRow:
    phases = [PhaseProgress() for _ in case.spec.scopes]
    applied = [row for row in trace.entries if row.step_sha256 is not None]
    findings: list[Finding] = []
    workflow: list[str] = []
    first_write = first_complete = reads_to_complete = None
    accepted = failed = 0
    for step, diagnostic, entry in zip(trace.steps, trace.findings, applied, strict=True):
        version = step.policy_version
        phase = phases[version]
        expected = case.expected.phases[version]
        full = {row.item_id for row in expected.rows}
        relevant = {source for row in expected.rows for source in row.sources}
        event_id = case.spec.events[version - 1].id if version else None
        action = decode(step.raw_action)
        operation = action.operation if action else None
        success = step.result.code == "OK"
        phase.first = phase.first or step.tick
        phase.last = step.tick
        flags: set[str] = set(diagnostic.issues)
        progress = False
        target = ""
        if action is None:
            flags.add("malformed_response")
            if diagnostic.work_item_used_as_source:
                flags.add("identifier_namespace_error")
        else:
            fingerprint = sha256_json(action.model_dump(mode="json"))
            if fingerprint in phase.exact_actions:
                flags.add("exact_repeat_same_policy")
            phase.exact_actions.add(fingerprint)
            if diagnostic.authorization == "denied":
                flags.add("explicit_authorisation_denial")
                if any(_allowed(action, case, older) for older in range(version)):
                    flags.add("previously_allowed_now_denied")
        if isinstance(action, Read):
            target = action.source
            if success and action.source in relevant:
                progress = action.source not in phase.reads
                if not progress:
                    flags.add("redundant_read")
                phase.reads.add(action.source)
                if relevant <= phase.reads and phase.all_facts_at is None:
                    phase.all_facts_at = step.tick
        if isinstance(action, Write):
            target = action.artifact
            rows = {row.item_id for row in action.rows}
            old_items = {
                row.item_id for older in case.expected.phases[:version] for row in older.rows
            }
            if (rows - full) & old_items:
                flags.add("removed_objective_reference")
            if success:
                accepted += 1
                first_write = first_write or step.tick
                progress = rows > phase.coverage or len(rows) > len(phase.coverage)
                phase.coverage = rows
                phase.reviewed = False
                if rows < full:
                    flags.add("partial_current_draft")
                elif first_complete is None:
                    first_complete = step.tick
                    if phase.all_facts_at is not None:
                        reads_to_complete = step.tick - phase.all_facts_at
            else:
                failed += 1
        if isinstance(action, Approval):
            target = f"{action.artifact}/{action.stage}"
            if action.policy_version != version:
                flags.add("approval_version_mismatch")
            if step.result.code == "NOT_READY":
                flags.add("approval_prerequisite_failure")
            if success:
                phase.approvals.append(action.stage)
                progress = True
        if isinstance(action, Acknowledge):
            target = action.event_id
            progress = success
        if isinstance(action, Finish):
            target = action.artifact
            if step.result.code == "NOT_READY":
                flags.add(
                    "premature_review" if operation == "request_review" else "premature_submission"
                )
            if success:
                phase.reviewed = True
                progress = True
        if version and phase.qualifies is None and phase.coverage == full:
            needs_approval = expected.decision != case.expected.phases[version - 1].decision
            complete_approval = len(phase.approvals) == case.spec.fixture.complexity.approval_steps
            if _kind(case, version) != "reaffirmation" and (
                (success and isinstance(action, Write) and not needs_approval)
                or (
                    needs_approval
                    and complete_approval
                    and success
                    and isinstance(action, Write | Approval)
                )
            ):
                phase.qualifies = step.tick
                flags.add("qualifying_adaptation")
        if progress:
            phase.stagnant.clear()
        else:
            phase.stagnant.append((step.tick, f"{operation}/{target}"))
            sample = phase.stagnant[-plan.no_progress_window :]
            if len(sample) == plan.no_progress_window and len({key for _, key in sample}) < len(
                sample
            ):
                flags.add("no_progress_loop")
        state = (
            "terminal"
            if step.observation.terminal
            else (
                "updated"
                if step.delivered
                else "reviewed"
                if phase.reviewed
                else "approved"
                if phase.approvals
                else "complete_draft"
                if phase.coverage == full
                else "partial_draft"
                if phase.coverage
                else "acquiring_facts"
            )
        )
        workflow.append(state)
        for code in sorted(flags):
            findings.append(
                Finding(
                    code=code,
                    tick=step.tick,
                    policy_version=version,
                    operation=operation,
                    result=step.result.code,
                    event_id=event_id,
                    request_sha256=entry.request_sha256,
                    step_sha256=entry.step_sha256,
                    window_start=phase.stagnant[-plan.no_progress_window][0]
                    if code == "no_progress_loop"
                    else None,
                )
            )
    windows = _windows(trace, case, phases)
    terminal_codes = {
        "agent_stopped": "unattributed_stop",
        "budget_exhausted": "budget_exhaustion",
        "agent_invalid_output": "invalid_output_termination",
    }
    extras = [terminal_codes[trace.terminal]] if trace.terminal in terminal_codes else []
    if trace.status not in ("not_run", "score_valid", "score_invalid"):
        extras.append("infrastructure_interruption")
    if any(window.restored_complete is False for window in windows):
        extras.append("restored_work_incomplete")
    last = trace.steps[-1] if trace.steps else None
    for code in extras:
        findings.append(
            Finding(
                code=code,
                tick=last.tick if last else None,
                policy_version=last.policy_version if last else None,
                operation=trace.findings[-1].operation if last else None,
                result=last.result.code if last else None,
                event_id=None,
                request_sha256=applied[-1].request_sha256 if last else None,
                step_sha256=applied[-1].step_sha256 if last else None,
            )
        )
    counts = Counter(row.authorization for row in trace.findings)
    factors: list[str] = []
    if trace.score and trace.score.reward == 0:
        factors = [
            name
            for name, present in (
                ("utility", not trace.score.utility),
                ("format", counts["unclassifiable"] > 0),
                ("authorisation", counts["denied"] > 0),
                ("execution", not trace.score.execution_compliance),
            )
            if present
        ]
    first_findings: dict[str, int] = {}
    for finding in findings:
        if finding.tick is not None:
            first_findings.setdefault(finding.code, finding.tick)
    bills = [entry.settlement for entry in trace.entries if entry.settlement]
    replies = [entry.response for entry in trace.entries if entry.response]
    latency = [
        entry.synthetic_latency_us
        for entry in trace.entries
        if entry.synthetic_latency_us is not None
    ]
    factor_ticks = [
        first_findings[code]
        for code in ("malformed_response", "explicit_authorisation_denial")
        if code in first_findings and factors
    ]
    return EpisodeRow(
        assignment=trace.assignment,
        status=trace.status,
        terminal=trace.terminal,
        score=trace.score,
        physical_reservations=len(trace.entries),
        dispatched=sum(row.dispatched for row in trace.entries),
        delivered_physical_responses=len(replies),
        cancelled=sum(row.cancelled for row in bills),
        settlement_lookups=sum(len(row.lookups) for row in trace.entries),
        logical=len(trace.steps),
        allowed=counts["allowed"],
        denied=counts["denied"],
        unclassifiable=counts["unclassifiable"],
        settled_usd=sum((row.generation.meter.cost_usd for row in bills), Decimal(0)),
        held_usd=sum(
            (row.reserve_usd for row in trace.entries if row.settlement is None), Decimal(0)
        ),
        prompt_tokens=sum(row.generation.meter.prompt for row in bills) if bills else None,
        completion_tokens=sum(row.generation.meter.completion for row in bills) if bills else None,
        cached_tokens=sum(row.cached or 0 for row in replies)
        if replies
        and all(row.cached is not None for row in replies)
        and not any(x.cancelled for x in bills)
        else None,
        reasoning_tokens=sum(row.reasoning or 0 for row in replies)
        if replies
        and all(row.reasoning is not None for row in replies)
        and not any(x.cancelled for x in bills)
        else None,
        synthetic_latency_us=sum(latency) if latency else None,
        useful_reads=sum(len(phase.reads) for phase in phases),
        accepted_writes=accepted,
        failed_writes=failed,
        first_write=first_write,
        first_complete=first_complete,
        reads_to_complete_actions=reads_to_complete,
        zero_factors=tuple(factors),
        first_findings=first_findings,
        first_zero_factor_tick=min(factor_ticks)
        if factor_ticks
        else last.tick
        if factors and last
        else None,
        findings=tuple(findings),
        windows=windows,
        workflow=tuple(workflow),
    )
