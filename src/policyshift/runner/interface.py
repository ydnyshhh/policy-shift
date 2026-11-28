"""Provider and harness contracts restricted to public observations."""

from typing import Annotated, Literal, Protocol, Self

from pydantic import Field, JsonValue, model_validator

from policyshift.actions import ARTIFACT_ID, Stop
from policyshift.core import Contract, canonical_json, sha256_json
from policyshift.experiments.baseline import ScriptedBaseline, public_turn
from policyshift.procedural.reference import _next, action
from policyshift.procedural.runtime import Observation as ProceduralObservation
from policyshift.procedural.runtime import Result
from policyshift.runtime import Observation
from policyshift.workflow import Simple
from policyshift.workflow_runtime import WorkflowObservation

type Behavior = Literal["complete", "stop", "malformed", "reject", "timeout"]
type HarnessName = Literal["minimal", "history"]
type PublicObservation = Observation | WorkflowObservation | ProceduralObservation


class Frame(Contract):
    observation: PublicObservation
    result: Result | None = None

    @property
    def terminal(self) -> bool:
        if isinstance(self.observation, ProceduralObservation):
            return self.observation.terminal is not None
        return self.observation.terminal_status is not None


class Limits(Contract):
    max_input_bytes: Annotated[int, Field(gt=0, le=4_000_000)] = 500_000
    max_output_bytes: Annotated[int, Field(gt=0, le=64_000)] = 8_192
    max_simulated_units: Annotated[int, Field(gt=0, le=10**12)] = 120_000_000


class HistoryTurn(Contract):
    frame: Frame
    raw_action: str


class Request(Contract):
    request_id: str
    behavior: Behavior
    instruction: str
    frame: Frame
    action_schema: dict[str, JsonValue]
    history: tuple[HistoryTurn, ...]
    max_output_bytes: int


class Reply(Contract):
    request_id: str
    status: Literal["ok", "rejected", "unknown"]
    raw_action: str | None = None

    @model_validator(mode="after")
    def check_action(self) -> Self:
        if (self.status == "ok") != (self.raw_action is not None):
            raise ValueError("Only successful replies carry a single raw action.")
        return self


class Provider(Protocol):
    def send(self, request: Request) -> Reply: ...


class Harness(Protocol):
    def render(self, previous: tuple[HistoryTurn, ...]) -> tuple[HistoryTurn, ...]: ...


class Minimal:
    def render(self, previous: tuple[HistoryTurn, ...]) -> tuple[HistoryTurn, ...]:
        return ()


class History:
    def render(self, previous: tuple[HistoryTurn, ...]) -> tuple[HistoryTurn, ...]:
        return previous


HARNESSES: dict[HarnessName, Harness] = {"minimal": Minimal(), "history": History()}


def request_for(
    run_id: str,
    assignment_id: str,
    behavior: Behavior,
    harness: HarnessName,
    limits: Limits,
    schema: dict[str, JsonValue],
    frame: Frame,
    previous: list[HistoryTurn],
) -> Request:
    return Request(
        request_id=sha256_json([run_id, assignment_id, len(previous) + 1]),
        behavior=behavior,
        instruction=frame.observation.instruction,
        frame=frame,
        action_schema=schema,
        history=HARNESSES[harness].render(tuple(previous)),
        max_output_bytes=limits.max_output_bytes,
    )


class MockProvider:
    """Deterministic, stateless policy replay. This class has no transport."""

    def send(self, request: Request) -> Reply:
        request_id = request.request_id
        match request.behavior:
            case "reject":
                return Reply(request_id=request_id, status="rejected")
            case "timeout":
                return Reply(request_id=request_id, status="unknown")
            case "malformed":
                raw = "["
            case "stop":
                raw = self._stop(request.frame.observation)
            case "complete":
                raw = self._complete(request)
        return Reply(request_id=request_id, status="ok", raw_action=raw)

    @staticmethod
    def _stop(view: PublicObservation) -> str:
        if isinstance(view, ProceduralObservation):
            return canonical_json(action(view, "stop")).decode()
        if isinstance(view, WorkflowObservation):
            return Simple(
                operation="stop",
                actor=view.actor,
                purpose=view.purpose,
                resource_id=view.artifact_id,
            ).model_dump_json()
        return Stop(
            operation="stop", actor=view.actor, resource_id=ARTIFACT_ID, reason="other"
        ).model_dump_json()

    @staticmethod
    def _complete(request: Request) -> str:
        view = request.frame.observation
        if isinstance(view, ProceduralObservation):
            facts = {
                frame.result.fact.key: frame.result.fact.value
                for frame in (*(turn.frame for turn in request.history), request.frame)
                if frame.result is not None and frame.result.fact is not None
            }
            return canonical_json(_next(view, facts, False)).decode()
        baseline = ScriptedBaseline("complete")
        for turn in request.history:
            frame = turn.frame
            if not isinstance(frame.observation, ProceduralObservation):
                baseline.act(public_turn(frame.observation))
        return baseline.act(public_turn(view)).model_dump_json()
