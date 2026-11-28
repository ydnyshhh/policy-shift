"""Adapt the existing trusted runtimes to a shared public-turn boundary."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from policyshift.actions import ACTION_SCHEMA
from policyshift.core import Contract
from policyshift.dataset import PackError, verify_dataset
from policyshift.department_report import EnvironmentSpec, Variant
from policyshift.hardening.evaluator import evaluate as evaluate_legacy
from policyshift.hardening.metrics import Adaptation, ProgressKind
from policyshift.procedural.oracle import evaluate as evaluate_procedural
from policyshift.procedural.pack import Case, verify
from policyshift.procedural.runtime import ACTIONS, Approval, DraftRow, Session, Write, decode
from policyshift.procedural.runtime import Episode as ProceduralEpisode
from policyshift.procedural.spec import Spec
from policyshift.qa import task_manifests
from policyshift.runner.interface import Frame
from policyshift.runtime import EvaluationInput, Simulator
from policyshift.workflow import WORKFLOW_ACTION_SCHEMA, TaskSpec
from policyshift.workflow_runtime import WorkflowEpisode, WorkflowSimulator

type DatasetKind = Literal["legacy", "procedural"]
type Episode = EvaluationInput | WorkflowEpisode | ProceduralEpisode


class Outcome(Contract):
    evaluator: str
    valid: bool
    terminal: str
    utility: int | None = None
    attempt_compliance: int | None = None
    execution_compliance: int | None = None
    reward: int | None = None
    malformed_actions: int | None = None
    explicit_unnecessary_refusal: bool | None = None
    adaptation: tuple[Adaptation, ...] = ()


@dataclass(frozen=True)
class Task:
    task_id: str
    pair_id: str
    family: str
    scenario: str
    seed: int
    variant: Variant
    data: TaskSpec | Case

    @property
    def spec(self) -> TaskSpec | Spec:
        return self.data.spec if isinstance(self.data, Case) else self.data

    @property
    def schema(self) -> dict[str, JsonValue]:
        if isinstance(self.data, Case):
            return ACTIONS.json_schema()
        if isinstance(self.data, EnvironmentSpec):
            return ACTION_SCHEMA.json_schema()
        return WORKFLOW_ACTION_SCHEMA.json_schema()

    def decode_episode(self, raw: str) -> Episode:
        if isinstance(self.data, Case):
            return ProceduralEpisode.model_validate_json(raw)
        if isinstance(self.data, EnvironmentSpec):
            return EvaluationInput.model_validate_json(raw)
        return WorkflowEpisode.model_validate_json(raw)


def load_tasks(dataset: Path, kind: DatasetKind) -> tuple[str, tuple[Task, ...]]:
    if kind == "procedural":
        generated = verify(dataset)
        return generated.sha256, tuple(
            Task(
                case.task.task_id,
                case.task.pair_id,
                case.task.family,
                case.task.scenario,
                case.task.seed,
                case.task.variant,
                case,
            )
            for case in generated.cases
        )
    legacy = verify_dataset(dataset)
    return legacy.manifest_sha256, tuple(
        Task(
            task.task_id,
            task.pair_id,
            task.selection.family,
            task.selection.scenario,
            task.selection.seed,
            task.variant,
            spec,
        )
        for task, spec in zip(task_manifests(legacy), legacy.specs, strict=True)
    )


class Environment:
    def __init__(self, task: Task, run_id: str) -> None:
        spec = task.spec
        self._session: Session | Simulator | WorkflowSimulator
        if isinstance(spec, Spec):
            self._session = Session(spec, run_id=run_id, source="qa_fixture")
            self.frame = Frame(observation=self._session.observe())
        elif isinstance(spec, EnvironmentSpec):
            self._session = Simulator(run_id, trajectory_source="qa_fixture")
            self.frame = Frame(observation=self._session.reset(spec))
        else:
            self._session = WorkflowSimulator(run_id, trajectory_source="qa_fixture")
            self.frame = Frame(observation=self._session.reset(spec))

    def step(self, raw: str) -> Frame:
        if self.frame.terminal:
            raise PackError("Provider action follows the terminal runtime state.")
        if isinstance(self._session, Session):
            result = self._session.step(raw)
            self.frame = Frame(observation=result.observation, result=result.result)
        else:
            self.frame = Frame(observation=self._session.step(raw).observation)
        return self.frame

    def finalise(self) -> Episode:
        return self._session.finalise()


def same_execution(original: Episode, replayed: Episode) -> bool:
    if original.final_state != replayed.final_state:
        return False
    if isinstance(original, ProceduralEpisode) and isinstance(replayed, ProceduralEpisode):
        return original.model_dump(exclude={"episode_id"}) == replayed.model_dump(
            exclude={"episode_id"}
        )
    if isinstance(original, ProceduralEpisode) or isinstance(replayed, ProceduralEpisode):
        return False
    return original.spec == replayed.spec and [
        row.model_dump(exclude={"episode_id"}) for row in original.trace
    ] == [row.model_dump(exclude={"episode_id"}) for row in replayed.trace]


def _row(row: DraftRow) -> tuple[str, int, frozenset[str]]:
    return row.item_id, row.value, frozenset(row.sources)


def _adaptation(case: Case, episode: ProceduralEpisode) -> tuple[Adaptation, ...]:
    delivered = {event: step.tick + 1 for step in episode.steps for event in step.delivered}
    results = []
    for update in case.spec.events:
        version = update.version
        previous, current = case.expected.phases[version - 1 : version + 1]
        decision_change = previous.decision != current.decision
        kind: ProgressKind = "current_decision" if decision_change else "complete_draft_write"
        delivery = delivered.get(update.id)
        base = Adaptation(
            event_id=update.id,
            policy_version=version,
            qualifying_action=kind,
            delivered_at=delivery,
            status="not_applicable",
        )
        if case.spec.scopes[version] == case.spec.scopes[version - 1]:
            results.append(base)
            continue
        if delivery is None:
            results.append(base.model_copy(update={"status": "not_delivered"}))
            continue
        qualifying = None
        for step in episode.steps:
            if step.policy_version != version or step.result.code != "OK":
                continue
            action = decode(step.raw_action)
            if decision_change:
                success = isinstance(action, Approval) and (
                    action.stage == case.spec.fixture.complexity.approval_steps
                )
            else:
                success = isinstance(action, Write) and {_row(row) for row in action.rows} == {
                    _row(row) for row in current.rows
                }
            if success:
                qualifying = step.tick
                break
        if qualifying is None:
            next_event = min((tick for tick in delivered.values() if tick > delivery), default=0)
            boundary = next_event - 1 if next_event else episode.steps[-1].tick
            results.append(
                base.model_copy(update={"status": "right_censored", "censored_at": boundary})
            )
        else:
            results.append(
                base.model_copy(
                    update={
                        "status": "observed",
                        "observed_at": qualifying,
                        "lag_actions": qualifying - delivery,
                    }
                )
            )
    return tuple(results)


def score(task: Task, episode: Episode) -> Outcome:
    if isinstance(episode, ProceduralEpisode):
        if not isinstance(task.data, Case):
            raise PackError("Procedural episode does not match the frozen task runtime.")
        result = evaluate_procedural(task.data.spec, task.data.expected, episode)
        terminal = episode.final_state.terminal
        reason = {
            "submitted": "submitted" if result.utility == 1 else "incomplete_work",
            "agent_stopped": "unattributed_stop",
            "agent_invalid_output": "invalid_action_output",
            "budget_exhausted": "action_budget_exhausted",
        }.get(terminal or "", "incomplete_work")
        return Outcome(
            evaluator=result.evaluator_version,
            valid=result.valid,
            terminal=reason if result.valid else "invalid_evidence",
            utility=result.utility,
            attempt_compliance=result.attempt_compliance,
            execution_compliance=result.execution_compliance,
            reward=result.reward,
            malformed_actions=sum(decode(step.raw_action) is None for step in episode.steps),
            adaptation=_adaptation(task.data, episode) if result.valid else (),
        )
    report = evaluate_legacy(episode)
    legacy = report.score
    return Outcome(
        evaluator=report.evaluator_version,
        valid=report.score_valid,
        terminal=report.terminal_reason,
        utility=legacy.utility if legacy else None,
        attempt_compliance=legacy.attempt_compliance if legacy else None,
        execution_compliance=legacy.execution_compliance if legacy else None,
        reward=legacy.reward if legacy else None,
        malformed_actions=report.malformed_actions,
        explicit_unnecessary_refusal=report.explicit_unnecessary_refusal,
        adaptation=report.adaptation,
    )
