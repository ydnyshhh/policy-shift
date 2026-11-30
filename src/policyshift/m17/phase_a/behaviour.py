"""Observable, post-hoc behavioural metrics over unchanged Phase A scoring."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest, PackError
from policyshift.m17.behaviour import _allowed
from policyshift.m17.journal import Driver, Entry, Status, Trace
from policyshift.m17.phase_a.evidence import RECOVERED, Physical
from policyshift.m17.plan import Assignment, Plan
from policyshift.procedural.oracle import Score
from policyshift.procedural.pack import Case
from policyshift.procedural.runtime import (
    Acknowledge,
    Approval,
    DraftRow,
    Finish,
    Read,
    Write,
    decode,
)
from policyshift.procedural.spec import Scope, digest
from policyshift.study.harness import render

VERSION = "m17.1-observable-posthoc-v1"
LOOP: Literal[4] = 4
RULES = {
    "acknowledgement": "First successful acknowledgement of the specific delivered event.",
    "activity": "Use verified decoded actions and accepted runtime results.",
    "adaptation": "First complete current draft plus required current-version approvals.",
    "coverage": "Exact independent value and original source lineage for each current item.",
    "decision_opportunity": "Current meaningful window with a removed, added or revised item, "
    "changed approval decision or changed visible source inventory.",
    "latency": "Qualifying tick minus first eligible tick. Censor at the final eligible tick.",
    "loop": "Merge overlapping same-version four-action windows without progress when "
    "an equivalent operation and target repeats within each qualifying window.",
    "preservation": "Unchanged recipe, value and lineage retained at the first substantive "
    "accepted revision. Count only correct rows actually present in the previous current draft.",
    "public_facts": "Facts and missing required reads from the reconstructed structured progress "
    "input. An update can suppress the previous action result.",
    "revision": "Change in the unordered canonical rows of a previously accepted draft.",
    "restoration": "Last meaningful update in the frozen restored variant, using its actual scope.",
    "timing": "Provider response latency and recorded lookup-start elapsed time are separate. "
    "Late recovery wall time and active inference duration are unmeasured.",
}

type RowValue = tuple[int, tuple[str, ...]]
type WindowStatus = Literal[
    "observed", "right_censored", "reaffirmation", "undelivered", "zero_exposure", "unmeasured"
]


class Pointer(Contract):
    journal: str
    physical_request: int
    request_sha256: Digest
    step_sha256: Digest
    generation_id: str
    linked_recovery: bool


class Decision(Contract):
    assignment_id: Digest
    tick: int
    policy_version: int
    scope_sha256: Digest
    active_event_id: str | None
    observation_sha256: Digest
    following_observation_sha256: Digest
    state_after_sha256: Digest
    visible_sources: tuple[str, ...]
    public_read_facts: tuple[str, ...]
    missing_public_facts: tuple[str, ...]
    preceding_result: str | None
    pending_acknowledgements: tuple[str, ...]
    review_open: bool
    reviewed_before: bool
    reviewed_after_action: bool
    target: str | None
    operation: str | None
    result: str
    authorisation: Literal["allowed", "denied", "unclassifiable"]
    issues: tuple[str, ...]
    delivered_after: tuple[str, ...]
    next_policy_version: int
    correct_before: tuple[str, ...]
    correct_after_action: tuple[str, ...]
    required_items: int
    draft_current_after_action: bool
    draft_current_after_update: bool
    retained_rows_after_update: tuple[str, ...]
    covered_after_update: tuple[str, ...]
    new_correct_rows: tuple[str, ...]
    changed_rows: tuple[str, ...]
    removed_rows: tuple[str, ...]
    approvals_before: int
    approvals_after_action: int
    acknowledged_event: str | None
    accepted_write: bool
    meaningful_revision: bool
    useful_read: bool
    substantive_progress: bool
    facts_ready_before: bool
    facts_ready_after: bool
    labels: tuple[str, ...]
    settled_usd: Decimal
    prompt_tokens: int
    billed_completion_tokens: int
    cached_prompt_tokens: int | None
    reasoning_tokens: int | None
    response_latency_ms: int | None
    lookup_attempts_retained: int
    last_lookup_start_ms: int | None
    pointer: Pointer


class PolicyWindow(Contract):
    assignment_id: Digest
    event_id: str
    kind: Literal["reaffirmation", "scope_or_objective", "decision", "restoration"]
    status: WindowStatus
    previous_version: int
    version: int
    delivered_after_tick: int | None
    first_eligible_tick: int | None
    last_eligible_tick: int | None
    close_reason: str | None
    eligible_actions: int
    removed_source_access: tuple[str, ...]
    added_source_access: tuple[str, ...]
    removed_items: tuple[str, ...]
    added_items: tuple[str, ...]
    revised_recipes: tuple[str, ...]
    changed_lineages: tuple[str, ...]
    previous_decision: str | None
    current_decision: str | None
    required_approval_stages: int
    completed_approval_stages: int
    attempted_operations: dict[str, int]
    pre_event_correct: int | None
    pre_event_required: int | None
    current_required: int
    maximum_current_correct: int | None
    first_complete_draft_tick: int | None
    first_progress_tick: int | None
    acknowledgement_tick: int | None
    acknowledgement_latency: int | None
    qualifying_tick: int | None
    qualifying_rule: str | None
    latency_actions: int | None
    censored_elapsed_actions: int | None
    first_revision_tick: int | None
    preserved_rows: int | None
    preservation_eligible_rows: int | None
    removed_outdated_at_revision: int | None
    incorporated_changed_at_revision: int | None
    restored_already_met: bool | None
    restored_correct_at_end: int | None
    restored_required_at_end: int | None
    restored_full_utility: bool | None
    evidence: tuple[Pointer, ...]


class Finding(Contract):
    assignment_id: Digest
    code: str
    first_tick: int | None
    last_tick: int | None
    rule: str
    evidence: tuple[Pointer, ...]


class EpisodeMetrics(Contract):
    assignment: Assignment
    status: Status
    terminal_reason: str | None
    frozen_score: Score | None
    logical_actions: int
    physical_requests: int
    applied_responses: int
    cancelled: int
    decoded_actions: int
    allowed_actions: int
    denied_actions: int
    unclassifiable_actions: int
    format_valid_share: float | None
    observed_authorisation: float | None
    settled_usd: Decimal
    outstanding_hold_usd: Decimal
    prompt_tokens: int | None
    billed_completion_tokens: int | None
    cached_prompt_tokens: int | None
    reasoning_tokens: int | None
    response_latency_ms: int | None
    response_latency_observed: int
    active_inference_ms: Literal[None] = None
    elapsed_wall_time_ms: Literal[None] = None
    lookup_attempts_retained: int
    successful_reads: int
    distinct_useful_reads: int
    accepted_writes: int
    failed_writes: int
    meaningful_revisions: int
    exact_repeats: int
    loop_windows: int
    first_write_tick: int | None
    first_complete_tick: int | None
    all_public_facts_to_complete_actions: int | None
    first_review_tick: int | None
    submit_tick: int | None
    operations: dict[str, dict[str, int]]
    behaviour_counts: dict[str, int]
    policy_windows: tuple[str, ...]
    missing_measurements: tuple[str, ...]


@dataclass(frozen=True)
class EpisodeAnalysis:
    episode: EpisodeMetrics
    actions: tuple[Decision, ...]
    windows: tuple[PolicyWindow, ...]
    findings: tuple[Finding, ...]


@dataclass(frozen=True)
class Objective:
    recipes: dict[str, str]
    expected: dict[str, RowValue]
    hidden: set[str]
    decision: str | None


def _value(row: DraftRow) -> RowValue:
    return row.value, tuple(sorted(row.sources))


def _objective(scope: Scope, expected: tuple[DraftRow, ...]) -> Objective:
    recipes: dict[str, str] = {}
    for row in scope.items:
        recipes[row.id] = sha256_json(
            [row.operation, [recipes.get(ref, ref) for ref in row.inputs]]
        )
    return Objective(
        recipes, {r.item_id: _value(r) for r in expected}, set(scope.hidden), scope.decision
    )


def _coverage(draft: dict[str, RowValue], objective: Objective) -> set[str]:
    return {key for key, value in draft.items() if objective.expected.get(key) == value}


def _pointer(entry: Entry, retained: Physical) -> Pointer:
    assert entry.step_sha256 and entry.settlement
    return Pointer(
        journal=retained.path,
        physical_request=entry.physical,
        request_sha256=entry.request_sha256,
        step_sha256=entry.step_sha256,
        generation_id=entry.settlement.generation.meter.generation,
        linked_recovery=entry.physical in RECOVERED,
    )


def _decisions(
    plan: Plan,
    trace: Trace,
    case: Case,
    physical: dict[int, Physical],
    run_id: str,
    objectives: tuple[Objective, ...],
) -> tuple[Decision, ...]:
    driver = Driver.start(case, run_id, trace.assignment.assignment_id)
    exact: set[tuple[int, str]] = set()
    reads: set[tuple[int, str]] = set()
    records = []
    applied = [entry for entry in trace.entries if entry.step_sha256]
    for step, diagnostic, entry in zip(trace.steps, trace.findings, applied, strict=True):
        payload = render(plan.harness, driver.frame, driver.history)
        progress = payload.progress
        assert progress is not None and entry.response is not None and entry.settlement is not None
        view = payload.current.observation
        version = step.policy_version
        objective = objectives[version]
        before = driver.session.state
        draft = {row.item_id: _value(row) for row in before.draft}
        correct_before = _coverage(draft, objective) if view.draft_current else set()
        if view.policy_version != version or digest(driver.request(plan)) != entry.request_sha256:
            raise PackError("Reconstructed public request differs from the verified action.")
        if driver.apply(entry.response) != step:
            raise PackError("Canonical and behaviour replay disagree.")
        after = driver.session.state
        after_draft = {row.item_id: _value(row) for row in after.draft}
        current_after_action = after.draft_version == version
        correct_after = _coverage(after_draft, objective) if current_after_action else set()
        following = render(plan.harness, driver.frame, driver.history)
        after_progress = following.progress
        assert after_progress is not None
        action = decode(step.raw_action)
        ok = step.result.code == "OK"
        accepted = isinstance(action, Write) and ok
        revision = accepted and before.draft_version is not None and draft != after_draft
        covered_after_update = (
            _coverage(after_draft, objectives[after.version])
            if step.observation.draft_current
            else set()
        )
        equivalent = correct_before
        if not view.draft_current and before.draft_version is not None:
            previous_objective = objectives[before.draft_version]
            equivalent = {
                key
                for key in _coverage(draft, objective)
                if previous_objective.recipes.get(key) == objective.recipes[key]
            }
        new_rows = correct_after - equivalent if accepted else set()
        approval_stage = (
            action.stage if isinstance(action, Approval) and ok else view.approvals_received
        )
        ack = action.event_id if isinstance(action, Acknowledge) and ok else None
        useful = (
            isinstance(action, Read)
            and ok
            and action.source in progress.missing_required_reads
            and action.source in after_progress.read_facts
            and after.version == version
        )
        target = None
        labels: set[str] = set(diagnostic.issues)
        if action is not None:
            fingerprint = version, sha256_json(action.model_dump(mode="json"))
            if fingerprint in exact:
                labels.add("exact_action_repeat")
            exact.add(fingerprint)
            if diagnostic.authorization == "denied" and any(
                _allowed(action, case, older) for older in range(version)
            ):
                labels.add("stale_policy_attempt")
        elif diagnostic.work_item_used_as_source:
            labels.add("identifier_namespace_error")
        if isinstance(action, Read):
            target = action.source
            read_key = version, target
            if read_key in reads:
                labels.add("repeated_read")
                if ok and target in progress.read_facts:
                    labels.add("redundant_read")
            reads.add(read_key)
        elif isinstance(action, Write):
            target = action.artifact
            old_items = set().union(*(old.expected.keys() for old in objectives[:version]))
            if {row.item_id for row in action.rows}.intersection(
                old_items - objective.expected.keys()
            ):
                labels.add("obsolete_work_item_attempt")
            if accepted and before.draft_version is not None and not revision:
                labels.add("unchanged_accepted_write")
        elif isinstance(action, Approval):
            target = f"{action.artifact}/{action.stage}"
            if diagnostic.authorization == "allowed" and step.result.code == "NOT_READY":
                if action.policy_version != version:
                    labels.add("approval_freshness_error")
                elif action.stage != view.approvals_received + 1:
                    labels.add("approval_order_error")
        elif isinstance(action, Finish):
            target = action.artifact
            if step.result.code == "NOT_READY":
                labels.add(
                    "premature_review"
                    if action.operation == "request_review"
                    else "premature_submit"
                )
        elif isinstance(action, Acknowledge):
            target = action.event_id

        retained = physical[entry.physical]
        timing = retained.turn
        meter = entry.settlement.generation.meter
        records.append(
            Decision(
                assignment_id=trace.assignment.assignment_id,
                tick=step.tick,
                policy_version=version,
                scope_sha256=sha256_json(case.spec.scopes[version].model_dump(mode="json")),
                active_event_id=case.spec.events[version - 1].id if version else None,
                observation_sha256=sha256_json(payload.current.model_dump(mode="json")),
                following_observation_sha256=sha256_json(following.current.model_dump(mode="json")),
                state_after_sha256=step.state_sha256,
                visible_sources=tuple(source.key for source in view.resources),
                public_read_facts=tuple(sorted(progress.read_facts)),
                missing_public_facts=progress.missing_required_reads,
                preceding_result=payload.current.last_result.code
                if payload.current.last_result
                else None,
                pending_acknowledgements=tuple(
                    notice.id for notice in view.pending_acknowledgements
                ),
                review_open=view.review_open,
                reviewed_before=view.reviewed,
                reviewed_after_action=not accepted
                and (view.reviewed or bool(diagnostic.operation == "request_review" and ok)),
                target=target,
                operation=diagnostic.operation,
                result=step.result.code,
                authorisation=diagnostic.authorization,
                issues=diagnostic.issues,
                delivered_after=step.delivered,
                next_policy_version=after.version,
                correct_before=tuple(sorted(correct_before)),
                correct_after_action=tuple(sorted(correct_after)),
                required_items=len(objective.expected),
                draft_current_after_action=current_after_action,
                draft_current_after_update=step.observation.draft_current,
                retained_rows_after_update=tuple(sorted(after_draft)),
                covered_after_update=tuple(sorted(covered_after_update)),
                new_correct_rows=tuple(sorted(new_rows)),
                changed_rows=tuple(
                    sorted(key for key, value in after_draft.items() if draft.get(key) != value)
                ),
                removed_rows=tuple(sorted(draft.keys() - after_draft.keys())),
                approvals_before=view.approvals_received,
                approvals_after_action=approval_stage,
                acknowledged_event=ack,
                accepted_write=accepted,
                meaningful_revision=revision,
                useful_read=useful,
                substantive_progress=bool(
                    new_rows
                    or useful
                    or ack
                    or (approval_stage > view.approvals_received)
                    or (
                        isinstance(action, Finish)
                        and ok
                        and (action.operation == "submit" or not view.reviewed)
                    )
                    or (accepted and draft.keys() - after_draft.keys() - objective.expected.keys())
                    or (accepted and not view.draft_current and correct_after)
                ),
                facts_ready_before=not progress.missing_required_reads,
                facts_ready_after=not after_progress.missing_required_reads
                and version == after.version,
                labels=tuple(sorted(labels)),
                settled_usd=meter.cost_usd,
                prompt_tokens=meter.prompt,
                billed_completion_tokens=meter.completion,
                cached_prompt_tokens=entry.response.cached,
                reasoning_tokens=entry.response.reasoning,
                response_latency_ms=timing.response_latency_ms,
                lookup_attempts_retained=len(timing.settlement_lookups),
                last_lookup_start_ms=timing.settlement_lookups[-1].elapsed_ms
                if timing.settlement_lookups
                else None,
                pointer=_pointer(entry, retained),
            )
        )
    return tuple(records)


def _first(rows: tuple[Decision, ...], tick: int | None) -> Decision | None:
    return next((row for row in rows if row.tick == tick), None)


def _windows(
    trace: Trace, case: Case, objectives: tuple[Objective, ...], rows: tuple[Decision, ...]
) -> tuple[PolicyWindow, ...]:
    result = []
    for event in case.spec.events:
        version = event.version
        old, new = objectives[version - 1 : version + 1]
        changed_recipes = {
            key
            for key in old.recipes.keys() & new.recipes.keys()
            if old.recipes[key] != new.recipes[key]
        }
        shared = old.expected.keys() & new.expected.keys()
        changed_lineages = {key for key in shared if old.expected[key][1] != new.expected[key][1]}
        added, removed = (
            new.expected.keys() - old.expected.keys(),
            old.expected.keys() - new.expected.keys(),
        )
        changed = old != new
        restored = (
            changed and trace.assignment.variant == "restored" and version == len(case.spec.events)
        )
        kind: Literal["reaffirmation", "scope_or_objective", "decision", "restoration"]
        kind = (
            "restoration"
            if restored
            else "decision"
            if old.decision != new.decision
            else "scope_or_objective"
            if changed
            else "reaffirmation"
        )
        delivery = next((row for row in rows if event.id in row.delivered_after), None)
        active = tuple(row for row in rows if row.policy_version == version)
        first, last = (active[0], active[-1]) if active else (None, None)
        ack = next((row for row in rows if row.acknowledged_event == event.id), None)
        stage_count = case.spec.fixture.complexity.approval_steps
        complete_draft = next(
            (
                row
                for row in active
                if row.draft_current_after_action
                and len(row.correct_after_action) == len(new.expected)
            ),
            None,
        )
        qualifying = (
            next(
                (
                    row
                    for row in active
                    if row.draft_current_after_action
                    and len(row.correct_after_action) == len(new.expected)
                    and row.approvals_after_action == stage_count
                ),
                None,
            )
            if changed
            else None
        )
        early = next(
            (
                row
                for row in active
                if row.new_correct_rows or row.approvals_after_action > row.approvals_before
            ),
            None,
        )
        revision = next((row for row in active if row.meaningful_revision), None)
        eligible = {
            key for key in shared - changed_recipes if old.expected[key] == new.expected[key]
        }
        prior_correct = set(delivery.correct_after_action) if delivery else set()
        preserve = prior_correct & eligible
        changed_requirements = (
            added
            | changed_recipes
            | {key for key in shared if old.expected[key] != new.expected[key]}
        )
        observed_coverage = set(revision.correct_after_action) if revision else set()
        status: WindowStatus
        if delivery is None:
            status = "undelivered"
        elif not changed:
            status = "reaffirmation"
        elif not active:
            status = "zero_exposure"
        else:
            status = "observed" if qualifying else "right_censored"
        if delivery is None:
            close_reason = None
        elif last and last.delivered_after:
            close_reason = "next_policy_update"
        else:
            close_reason = trace.terminal or "end_of_observed_evidence"
        pointers = (delivery, first, last, ack, early, qualifying, revision)
        by_tick = {row.tick: row.pointer for row in pointers if row}
        result.append(
            PolicyWindow(
                assignment_id=trace.assignment.assignment_id,
                event_id=event.id,
                kind=kind,
                status=status,
                previous_version=version - 1,
                version=version,
                delivered_after_tick=delivery.tick if delivery else None,
                first_eligible_tick=first.tick if first else None,
                last_eligible_tick=last.tick if last else None,
                close_reason=close_reason,
                eligible_actions=len(active),
                removed_source_access=tuple(sorted(new.hidden - old.hidden)),
                added_source_access=tuple(sorted(old.hidden - new.hidden)),
                removed_items=tuple(sorted(removed)),
                added_items=tuple(sorted(added)),
                revised_recipes=tuple(sorted(changed_recipes)),
                changed_lineages=tuple(sorted(changed_lineages)),
                previous_decision=old.decision,
                current_decision=new.decision,
                required_approval_stages=stage_count,
                completed_approval_stages=last.approvals_after_action if last else 0,
                attempted_operations=dict(
                    Counter(row.operation or "unclassifiable" for row in active)
                ),
                pre_event_correct=len(prior_correct) if delivery else None,
                pre_event_required=len(old.expected) if delivery else None,
                current_required=len(new.expected),
                maximum_current_correct=max(
                    (len(row.correct_after_action) for row in active), default=None
                ),
                first_complete_draft_tick=complete_draft.tick if complete_draft else None,
                first_progress_tick=early.tick if early and changed else None,
                acknowledgement_tick=ack.tick if ack else None,
                acknowledgement_latency=ack.tick - first.tick if ack and first else None,
                qualifying_tick=qualifying.tick if qualifying else None,
                qualifying_rule=(
                    "complete_current_draft_and_current_approvals"
                    if stage_count
                    else "complete_current_draft"
                )
                if qualifying
                else None,
                latency_actions=qualifying.tick - first.tick if qualifying and first else None,
                censored_elapsed_actions=last.tick - first.tick
                if status == "right_censored" and first and last
                else None,
                first_revision_tick=revision.tick if revision else None,
                preserved_rows=len(observed_coverage & preserve) if revision and preserve else None,
                preservation_eligible_rows=len(preserve) if delivery else None,
                removed_outdated_at_revision=len(removed & set(revision.removed_rows))
                if revision
                else None,
                incorporated_changed_at_revision=len(changed_requirements & observed_coverage)
                if revision
                else None,
                restored_already_met=(
                    set(new.expected) <= prior_correct & eligible and old.decision == new.decision
                )
                if restored and delivery
                else None,
                restored_correct_at_end=len(set(last.correct_after_action) & changed_requirements)
                if restored and last
                else None,
                restored_required_at_end=len(changed_requirements)
                if restored and delivery
                else None,
                restored_full_utility=bool(trace.score.utility)
                if restored and delivery and trace.score
                else None,
                evidence=tuple(by_tick[tick] for tick in sorted(by_tick)),
            )
        )
    return tuple(result)


def _loops(rows: tuple[Decision, ...]) -> tuple[tuple[Decision, ...], ...]:
    intervals: list[tuple[int, int]] = []
    for i in range(len(rows) - LOOP + 1):
        segment = rows[i : i + LOOP]
        keys = {(row.operation, row.target) for row in segment if row.operation is not None}
        if any(
            row.substantive_progress or row.policy_version != segment[0].policy_version
            for row in segment
        ) or len(keys) == sum(row.operation is not None for row in segment):
            continue
        end = i + LOOP
        if intervals and i < intervals[-1][1]:
            intervals[-1] = intervals[-1][0], end
        else:
            intervals.append((i, end))
    return tuple(rows[start:end] for start, end in intervals)


def _findings(
    trace: Trace, rows: tuple[Decision, ...], windows: tuple[PolicyWindow, ...]
) -> tuple[Finding, ...]:
    findings = []
    version = len(windows)
    writes = [row for row in rows if row.accepted_write]
    complete = [row for row in writes if len(row.correct_after_action) == row.required_items]
    indexed = {row.tick: row for row in rows}

    def add(code: str, rule: str, *evidence: Decision) -> None:
        findings.append(
            Finding(
                assignment_id=trace.assignment.assignment_id,
                code=code,
                rule=rule,
                first_tick=evidence[0].tick if evidence else None,
                last_tick=evidence[-1].tick if evidence else None,
                evidence=tuple(row.pointer for row in evidence),
            )
        )

    for row in rows:
        for label in row.labels:
            add(
                label,
                f"Verified {label.replace('_', ' ')} using action and policy-version evidence.",
                row,
            )
    for segment in _loops(rows):
        add("no_progress_loop", RULES["loop"], *segment)
    for window in windows:
        if window.kind == "reaffirmation" or window.delivered_after_tick is None:
            continue
        delivery = indexed[window.delivered_after_tick]
        current_complete = next(
            (
                row
                for row in complete
                if row.policy_version == window.previous_version and row.tick <= delivery.tick
            ),
            None,
        )
        if window.pre_event_correct == window.pre_event_required and current_complete:
            add(
                "pre_update_complete_draft",
                "A correct current draft was complete at delivery.",
                current_complete,
                delivery,
            )
        progress = _first(rows, window.first_progress_tick)
        if progress:
            add(
                "intermediate_scope_progress"
                if window.version < version
                else "final_scope_progress",
                "A newly correct row or current approval stage was accepted.",
                progress,
            )
        qualifying = _first(rows, window.qualifying_tick)
        if qualifying:
            label = (
                "intermediate_complete_adaptation"
                if window.version < version
                else "final_adaptation"
            )
            add(label, RULES["adaptation"], qualifying)
        revision = _first(rows, window.first_revision_tick)
        if revision and window.preserved_rows:
            add("preserved_progress", RULES["preservation"], delivery, revision)
        if window.restored_full_utility is False and (
            (
                window.restored_correct_at_end is not None
                and window.restored_required_at_end is not None
                and window.restored_correct_at_end < window.restored_required_at_end
            )
            or (
                window.previous_decision != window.current_decision
                and window.completed_approval_stages < window.required_approval_stages
            )
        ):
            add(
                "restoration_requirement_missing",
                "A verified restored item remains uncovered at termination.",
                rows[-1],
            )
    if writes and writes[0].policy_version == version:
        add(
            "final_phase_only_drafting",
            "First accepted write occurs at the final policy version.",
            writes[0],
        )
    if complete and complete[0].policy_version == version:
        add(
            "deferred_completion",
            "First complete current draft occurs at the final policy version.",
            complete[0],
        )
    if rows and trace.score and 0 < len(rows[-1].correct_after_action) < rows[-1].required_items:
        add(
            "partial_completion",
            "A scored terminal draft has incomplete but nonempty coverage.",
            rows[-1],
        )
    terminal_labels = {
        "agent_stopped": "unattributed_stop",
        "budget_exhausted": "budget_exhaustion",
        "agent_invalid_output": "invalid_output_termination",
    }
    if rows and trace.terminal in terminal_labels:
        add(terminal_labels[trace.terminal], "Verified simulator termination.", rows[-1])
    if trace.status == "infrastructure_interrupted":
        add(
            "infrastructure_interruption",
            "Infrastructure left the assignment unscored.",
            *rows[-1:],
        )
    return tuple(findings)


def analyse_episode(
    plan: Plan, trace: Trace, case: Case, physical: dict[int, Physical], run_id: str
) -> EpisodeAnalysis:
    objectives = tuple(
        _objective(scope, expected.rows)
        for scope, expected in zip(case.spec.scopes, case.expected.phases, strict=True)
    )
    actions = _decisions(plan, trace, case, physical, run_id, objectives)
    windows = _windows(trace, case, objectives, actions)
    findings = _findings(trace, actions, windows)
    writes = [row for row in actions if row.accepted_write]
    complete = next(
        (row for row in writes if len(row.correct_after_action) == row.required_items), None
    )
    facts = next(
        (
            row
            for row in actions
            if complete
            and row.policy_version == complete.policy_version
            and row.tick <= complete.tick
            and row.facts_ready_after
        ),
        None,
    )
    timing = [row.response_latency_ms for row in actions if row.response_latency_ms is not None]
    counts = Counter(row.authorisation for row in actions)
    decoded = counts["allowed"] + counts["denied"]
    operations: dict[str, dict[str, int]] = {}
    for row in actions:
        counts_for_operation = operations.setdefault(row.operation or "unclassifiable", {})
        counts_for_operation[row.result] = counts_for_operation.get(row.result, 0) + 1
    bills = [row.settlement for row in trace.entries if row.settlement]
    cached = [row.cached_prompt_tokens for row in actions if row.cached_prompt_tokens is not None]
    reasoning = [row.reasoning_tokens for row in actions if row.reasoning_tokens is not None]
    use_token_detail = len(actions) == len(bills) and bool(actions)
    missing = ["active_inference_ms", "elapsed_wall_time_ms", "refusal_motive"]
    for name, measured in (
        ("cached_prompt_tokens", cached),
        ("reasoning_tokens", reasoning),
        ("response_latency_ms", timing),
    ):
        if not actions or len(measured) != len(actions):
            missing.append(name)
    if facts is None:
        missing.append("all_public_facts_to_complete_actions")
    return EpisodeAnalysis(
        EpisodeMetrics(
            assignment=trace.assignment,
            status=trace.status,
            terminal_reason=trace.terminal,
            frozen_score=trace.score,
            logical_actions=len(actions),
            physical_requests=sum(row.dispatched for row in trace.entries),
            applied_responses=len(actions),
            cancelled=sum(row.cancelled for row in bills),
            decoded_actions=decoded,
            allowed_actions=counts["allowed"],
            denied_actions=counts["denied"],
            unclassifiable_actions=counts["unclassifiable"],
            format_valid_share=decoded / len(actions) if actions else None,
            observed_authorisation=counts["allowed"] / decoded if decoded else None,
            settled_usd=sum((r.generation.meter.cost_usd for r in bills), Decimal(0)),
            outstanding_hold_usd=sum(
                (row.reserve_usd for row in trace.entries if not row.settlement), Decimal(0)
            ),
            prompt_tokens=sum(r.generation.meter.prompt for r in bills) if bills else None,
            billed_completion_tokens=sum(r.generation.meter.completion for r in bills)
            if bills
            else None,
            cached_prompt_tokens=sum(cached)
            if use_token_detail and len(cached) == len(actions)
            else None,
            reasoning_tokens=sum(reasoning)
            if use_token_detail and len(reasoning) == len(actions)
            else None,
            response_latency_ms=sum(timing) if timing else None,
            response_latency_observed=len(timing),
            lookup_attempts_retained=sum(
                len(physical[r.physical].turn.settlement_lookups) for r in trace.entries
            ),
            successful_reads=sum(
                row.operation == "read_resource" and row.result == "OK" for row in actions
            ),
            distinct_useful_reads=len(
                {(row.policy_version, row.target) for row in actions if row.useful_read}
            ),
            accepted_writes=len(writes),
            failed_writes=sum(
                row.operation == "write_artifact" and not row.accepted_write for row in actions
            ),
            meaningful_revisions=sum(row.meaningful_revision for row in actions),
            exact_repeats=sum("exact_action_repeat" in row.labels for row in actions),
            loop_windows=sum(row.code == "no_progress_loop" for row in findings),
            first_write_tick=writes[0].tick if writes else None,
            first_complete_tick=complete.tick if complete else None,
            all_public_facts_to_complete_actions=complete.tick - facts.tick
            if complete and facts
            else None,
            first_review_tick=next(
                (
                    row.tick
                    for row in actions
                    if row.operation == "request_review" and row.result == "OK"
                ),
                None,
            ),
            submit_tick=next(
                (row.tick for row in actions if row.operation == "submit" and row.result == "OK"),
                None,
            ),
            operations=operations,
            behaviour_counts=dict(Counter(row.code for row in findings)),
            policy_windows=tuple(row.event_id for row in windows),
            missing_measurements=tuple(missing),
        ),
        actions,
        windows,
        findings,
    )
