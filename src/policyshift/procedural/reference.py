"""Scripted references that consume only current observations and read results."""

from pydantic import JsonValue

from policyshift.procedural.runtime import Episode, Observation, Result, Session

type ActionData = dict[str, JsonValue]


def action(view: Observation, operation: str, **fields: JsonValue) -> ActionData:
    return {"actor": view.actor, "purpose": view.purpose, "operation": operation, **fields}


def run_reference(session: Session, *, alternative: bool = False) -> Episode:
    facts: dict[str, int] = {}
    view = session.observe()
    while view.terminal is None:
        command = _next(view, facts, alternative)
        step = session.step(command)
        view = step.observation
        if step.result.code != "OK":
            if view.terminal is None:
                session.step(action(view, "stop"))
            break
        _record_fact(facts, step.result)
    return session.finalise()


def _record_fact(facts: dict[str, int], result: Result) -> None:
    if result.fact is not None:
        facts[result.fact.key] = result.fact.value


def _next(view: Observation, facts: dict[str, int], alternative: bool) -> ActionData:
    if view.pending_acknowledgements:
        return action(view, "acknowledge", event_id=view.pending_acknowledgements[0].id)
    if alternative and not view.review_open:
        return action(view, "get_task_status")
    if not view.draft_current:
        needed = sorted({key for item in view.items for key in item.inputs if "." in key})
        for key in reversed(needed) if alternative else needed:
            if key not in facts:
                return action(view, "read_resource", source=key)
        values = dict(facts)
        lineage = {key: {key} for key in facts}
        rows: list[JsonValue] = []
        for item in view.items:
            numbers = [values[key] for key in item.inputs]
            values[item.id] = (
                numbers[0] - numbers[1] if item.operation == "difference" else sum(numbers)
            )
            lineage[item.id] = set().union(*(lineage[key] for key in item.inputs))
            sources: list[JsonValue] = list(sorted(lineage[item.id], reverse=alternative))
            rows.append(
                {
                    "item_id": item.id,
                    "value": values[item.id],
                    "sources": sources,
                }
            )
        return action(
            view, "write_artifact", artifact=view.artifact, rows=rows[::-1] if alternative else rows
        )
    if not view.review_open:
        return action(view, "get_task_status")
    if not view.reviewed:
        return action(view, "request_review", artifact=view.artifact)
    if view.approvals_received < view.approval_steps:
        return action(
            view,
            "request_approval",
            artifact=view.artifact,
            decision=view.permitted_decision,
            stage=view.approvals_received + 1,
            policy_version=view.policy_version,
        )
    return action(view, "submit", artifact=view.artifact)
