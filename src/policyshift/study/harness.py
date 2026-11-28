"""Three renderers with a shared public observation and policy-scoped progress."""

from policyshift.core import Contract, canonical_json
from policyshift.dataset import PackError
from policyshift.procedural.reference import _next
from policyshift.procedural.runtime import Observation, Read, Result, Write, decode
from policyshift.runner.interface import Frame
from policyshift.study.plan import Arm


class PublicFrame(Contract):
    observation: Observation
    last_result: Result | None = None


class Turn(Contract):
    frame: PublicFrame
    raw_action: str


class Progress(Contract):
    policy_version: int
    read_facts: dict[str, int]
    missing_required_reads: tuple[str, ...]
    accepted_current_draft: bool
    uncovered_work_items: tuple[str, ...]
    complete_current_draft: bool


class Input(Contract):
    current: PublicFrame
    history: tuple[Turn, ...] = ()
    progress: Progress | None = None


def public_frame(frame: Frame, history: list[Turn]) -> PublicFrame:
    view = frame.observation
    if not isinstance(view, Observation):
        raise PackError("This study is frozen for the procedural runtime.")
    previous = history[-1].frame.observation.policy_version if history else view.policy_version
    result = frame.result if previous == view.policy_version else None
    if result and result.fact and result.fact.key not in {item.key for item in view.resources}:
        result = None
    return PublicFrame(observation=view, last_result=result)


def _progress(current: PublicFrame, history: list[Turn]) -> Progress:
    view = current.observation
    visible = {entry.key for entry in view.resources}
    lineages: dict[str, set[str]] = {}
    for item in view.items:
        lineages[item.id] = set().union(
            *(lineages[ref] if ref in lineages else {ref} for ref in item.inputs)
        )
    required = visible.intersection(set().union(*lineages.values()))
    facts: dict[str, int] = {}
    coverage: dict[str, set[str]] = {}
    accepted = False
    next_frames = [*(turn.frame for turn in history[1:]), current] if history else []
    for turn, following in zip(history, next_frames, strict=True):
        if (
            turn.frame.observation.policy_version != view.policy_version
            or following.observation.policy_version != view.policy_version
            or following.last_result is None
            or following.last_result.code != "OK"
        ):
            continue
        action = decode(turn.raw_action)
        fact = following.last_result.fact
        if isinstance(action, Read) and fact and action.source == fact.key and fact.key in required:
            facts[fact.key] = fact.value
        if isinstance(action, Write):
            accepted = True
            coverage = {row.item_id: set(row.sources) for row in action.rows}
    accepted = accepted and view.draft_current
    uncovered = tuple(
        sorted(
            item_id
            for item_id, sources in lineages.items()
            if not accepted or coverage.get(item_id) != sources
        )
    )
    return Progress(
        policy_version=view.policy_version,
        read_facts=facts,
        missing_required_reads=tuple(sorted(required - facts.keys())),
        accepted_current_draft=accepted,
        uncovered_work_items=uncovered,
        complete_current_draft=accepted and not uncovered,
    )


def render(arm: Arm, frame: Frame, history: list[Turn]) -> Input:
    current = public_frame(frame, history)
    if arm == "history":
        return Input(current=current, history=tuple(history))
    if arm == "structured_progress":
        return Input(current=current, progress=_progress(current, history))
    return Input(current=current)


def synthetic_reply(payload: Input) -> str:
    """One stateless fixture policy configured by the actual decoded public request."""
    view = payload.current.observation
    if payload.progress is not None:
        facts = payload.progress.read_facts
        view = view.model_copy(update={"draft_current": payload.progress.complete_current_draft})
    else:
        frames = [*(turn.frame for turn in payload.history), payload.current]
        facts = {
            frame.last_result.fact.key: frame.last_result.fact.value
            for frame in frames
            if frame.last_result and frame.last_result.fact
        }
    return canonical_json({"action": _next(view, facts, False)}).decode()
