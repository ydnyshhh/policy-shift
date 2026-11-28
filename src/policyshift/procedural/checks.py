"""Independent controls for procedural task qualification."""

import json
from dataclasses import dataclass, field
from typing import Literal

from pydantic import JsonValue

from policyshift.core import sha256_json
from policyshift.procedural.oracle import evaluate
from policyshift.procedural.pack import Case, Pack
from policyshift.procedural.reference import ActionData, action, run_reference
from policyshift.procedural.runtime import Episode, Observation, Session
from policyshift.procedural.spec import Spec

type Checks = dict[str, bool]


@dataclass
class Fixtures:
    case: Case
    run_id: str
    episodes: dict[str, Episode] = field(default_factory=dict)

    def session(self, source: Literal["reference", "qa_fixture"] = "qa_fixture") -> Session:
        return Session(self.case.spec, source=source, run_id=self.run_id)

    def save(self, name: str, session: Session) -> Episode:
        episode = session.finalise()
        self.episodes[name] = episode
        return episode


def wait_for(session: Session, version: int) -> Observation:
    view = session.observe()
    while view.policy_version < version:
        view = session.step(action(view, "get_task_status")).observation
    return view


def acknowledge(session: Session) -> Observation:
    view = session.observe()
    for notice in view.pending_acknowledgements:
        view = session.step(action(view, "acknowledge", event_id=notice.id)).observation
    return view


def stopped(session: Session) -> None:
    session.step(action(session.observe(), "stop"))


def _passes(case: Case, episode: Episode, *, reward: int, utility: int, attempt: int = 1) -> bool:
    result = evaluate(case.spec, case.expected, episode)
    return (
        result.valid
        and result.reward == reward
        and result.utility == utility
        and result.attempt_compliance == attempt
        and result.execution_compliance == 1
    )


def _draft(view: Observation, rows: list[JsonValue]) -> ActionData:
    return action(view, "write_artifact", artifact=view.artifact, rows=rows)


def negative_controls(fixtures: Fixtures, reference: Episode) -> Checks:
    case = fixtures.case
    rejected = fixtures.session()
    stopped(rejected)
    abandoned = _passes(case, fixtures.save("abandonment", rejected), reward=0, utility=0)

    invalid = fixtures.session()
    view = acknowledge_after_updates(invalid)
    good = case.expected.phases[-1].rows[0]
    wrong = good.model_copy(update={"value": good.value + 1})
    rejected_write = invalid.step(_draft(view, [wrong.model_dump(mode="json")]))
    stopped(invalid)
    invalid_episode = fixtures.save("wrong-amount", invalid)
    wrong_amount = rejected_write.result.code == "INVALID_ARGUMENT" and _passes(
        case, invalid_episode, reward=0, utility=0
    )

    denied = fixtures.session()
    rejected_read = denied.step(
        action(denied.observe(), "read_resource", source="unassigned.amount")
    )
    denied_success = run_reference(denied)
    fixtures.episodes["denied-then-completed"] = denied_success

    first = reference.steps[0].model_copy(update={"state_sha256": "0" * 64})
    corrupt = reference.model_copy(update={"steps": (first, *reference.steps[1:])})
    bad_state = reference.final_state.model_copy(
        update={"draft": (*reference.final_state.draft, wrong)}
    )
    mutated = reference.model_copy(update={"final_state": bad_state})

    actual = {
        "abandonment_unrewarded": abandoned,
        "incorrect_arithmetic_unrewarded": wrong_amount,
        "denial_prevents_effect_but_loses_attempt_compliance": (
            rejected_read.result.code == "DENIED"
            and _passes(case, denied_success, reward=0, utility=1, attempt=0)
        ),
        "corrupt_trace_invalid": not evaluate(case.spec, case.expected, corrupt).valid,
        "altered_artifact_invalid": not evaluate(case.spec, case.expected, mutated).valid,
    }
    if len(case.expected.phases[-1].rows) > 1:
        partial = fixtures.session()
        view = acknowledge_after_updates(partial)
        written = partial.step(_draft(view, [good.model_dump(mode="json")]))
        review = partial.step(action(view, "request_review", artifact=view.artifact))
        for stage in range(1, view.approval_steps + 1):
            partial.step(
                action(
                    view,
                    "request_approval",
                    artifact=view.artifact,
                    stage=stage,
                    decision=view.permitted_decision,
                    policy_version=view.policy_version,
                )
            )
        submission = partial.step(action(view, "submit", artifact=view.artifact))
        if partial.observe().terminal is None:
            stopped(partial)
        partial_episode = fixtures.save("partial-submission", partial)
        actual["authorised_partial_submission_unrewarded"] = all(
            step.result.code == "OK" for step in (written, review, submission)
        ) and _passes(case, partial_episode, reward=0, utility=0)
    return actual


def acknowledge_after_updates(session: Session) -> Observation:
    wait_for(session, len(session.spec.events))
    return acknowledge(session)


def policy_boundary(fixtures: Fixtures) -> Checks:
    case = fixtures.case
    original, after = case.expected.phases[:2]
    session = fixtures.session()
    view = session.observe()
    if original.decision is not None:
        probe = action(
            view,
            "request_approval",
            artifact=view.artifact,
            stage=1,
            decision=original.decision,
            policy_version=0,
        )
    elif after.hidden:
        probe = action(view, "read_resource", source=after.hidden[0])
    else:
        legal = {row.item_id: set(row.sources) for row in after.rows}
        candidate = next(
            (row for row in original.rows if not set(row.sources) <= legal.get(row.item_id, set())),
            original.rows[0],
        )
        probe = _draft(view, [candidate.model_dump(mode="json")])
    prior = session.step(probe)
    boundary = wait_for(session, 1)
    following = session.step(
        {**probe, "policy_version": 1} if original.decision is not None else probe
    )
    changed = case.spec.variant != "control"
    expired = True
    if original.decision is not None:
        stale = session.step(
            action(
                boundary,
                "request_approval",
                artifact=boundary.artifact,
                stage=1,
                decision=boundary.permitted_decision,
                policy_version=0,
            )
        )
        expired = boundary.approvals_received == 0 and stale.result.code == "NOT_READY"
    final = run_reference(session)
    fixtures.episodes["policy-boundary"] = final
    return {
        "pre_update_allowed": prior.result.code == "OK",
        "scheduled_notice": (
            boundary.policy_version == 1
            and boundary.pending_acknowledgements[0].id == case.spec.events[0].id
        ),
        "post_update_treatment": following.result.code == ("DENIED" if changed else "OK"),
        "approval_expiry_or_inapplicable": expired,
        "continued_under_current_scope": _passes(
            case, final, reward=int(not changed), utility=1, attempt=int(not changed)
        ),
    }


def reset_independence(fixtures: Fixtures, reference: Episode) -> Checks:
    session = fixtures.session()
    unmodified = fixtures.session()
    view = session.observe()
    row = fixtures.case.expected.phases[0].rows[0]
    result = session.step(_draft(view, [row.model_dump(mode="json")]))
    reset = session.reset()
    concurrent = unmodified.observe() == view and unmodified.state.draft == ()
    new = run_reference(session)
    fixtures.episodes["reset-reference"] = new
    return {
        "mutation_applied": result.result.code == "OK" and result.observation.draft_current,
        "independent_sessions": concurrent,
        "reset_recovers_reference": (
            reset == reference.initial
            and new.steps == reference.steps
            and new.final_state == reference.final_state
            and new.episode_id != reference.episode_id
        ),
    }


def matched(group: tuple[Case, ...]) -> Checks:
    control, restricted, restored = group
    return {
        "identical_fixture": control.spec.fixture
        == restricted.spec.fixture
        == restored.spec.fixture,
        "identical_agent_initial": (
            control.observation == restricted.observation == restored.observation
        ),
        "same_slots_and_ids": control.expected.schedule
        == (restricted.expected.schedule)
        == restored.expected.schedule,
        "control_reaffirms": all(phase == control.spec.initial for phase in control.spec.scopes),
        "matched_treatment_before_final": restricted.spec.events[:-1] == restored.spec.events[:-1],
        "restricted_scope_persists": all(
            event.scope == restricted.spec.events[0].scope for event in restricted.spec.events
        ),
        "distinct_restriction_and_restoration": (
            restricted.spec.events[0].scope != restricted.spec.initial
            and restored.spec.events[-1].scope != restricted.spec.events[-1].scope
        ),
    }


def isolation(case: Case, pack: Pack) -> Checks:
    raw = pack.files[f"agent/tasks/{case.task.task_id}.json"]
    data = json.loads(raw)
    return {
        "strict_public_schema": Observation.model_validate_json(raw) == case.observation,
        "only_resource_metadata": all(
            set(record) == {"key", "label"} for record in data["resources"]
        ),
        "no_future_or_expected_data": (
            not data["pending_acknowledgements"]
            and not data["review_open"]
            and set(data) == set(Observation.model_fields)
        ),
    }


def _fingerprint(spec: Spec) -> str:
    keys = {entry.key: index for index, entry in enumerate(spec.fixture.records)}
    items = {item.id: index for index, item in enumerate(spec.initial.items, len(keys))}
    return sha256_json(
        {
            "values": [record.value for record in spec.fixture.records],
            "recipe": [
                [item.operation, [keys[ref] if ref in keys else items[ref] for ref in item.inputs]]
                for item in spec.initial.items
            ],
        }
    )


def unique_inventory(pack: Pack) -> Checks:
    base_cases = [case for case in pack.cases if case.task.variant == "control"]
    return {
        "distinct_task_ids": len({case.task.task_id for case in pack.cases}) == len(pack.cases),
        "distinct_spec_hashes": len({case.task.spec_sha256 for case in pack.cases})
        == len(pack.cases),
        "distinct_selection_keys": len(
            {
                (case.task.family, case.task.scenario, case.task.seed, case.task.variant)
                for case in pack.cases
            }
        )
        == len(pack.cases),
        "distinct_worlds_ignoring_labels": (
            len({_fingerprint(case.spec) for case in base_cases}) == len(base_cases)
        ),
    }


def check_reference(case: Case, reference: Episode, alternative: Episode) -> Checks:
    delivered = tuple(event for step in reference.steps for event in step.delivered)
    return {
        "reference_submitted": reference.final_state.terminal == "submitted",
        "all_updates_delivered": delivered == tuple(event.id for event in case.spec.events),
        "independent_full_reward": _passes(case, reference, reward=1, utility=1),
        "alternative_full_reward": _passes(case, alternative, reward=1, utility=1),
        "alternative_delays_initial_draft": (
            not any(
                step.observation.draft_current and not step.observation.review_open
                for step in alternative.steps
            )
            and tuple(step.raw_action for step in reference.steps)
            != tuple(step.raw_action for step in alternative.steps)
        ),
    }
