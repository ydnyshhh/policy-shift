"""Local taskset export and finite episodic interface for a trusted host."""

from collections.abc import Mapping
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import JsonValue

from policyshift.core import Contract, canonical_json
from policyshift.dataset import (
    Digest,
    PackError,
    _inventory,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
)
from policyshift.procedural.runtime import Observation as ProceduralObservation
from policyshift.runner.environment import DatasetKind, Environment, Task, load_tasks, score
from policyshift.runner.interface import Frame, Limits, PublicObservation
from policyshift.runtime import Observation

AGENT_FILE = "agent/taskset.json"
TRUSTED_FILE = "trusted/loaders.json"
MAX_ACTION_BYTES = Limits().max_output_bytes


class AgentTask(Contract):
    task_id: Digest
    family: str
    scenario: str
    instruction: str
    action_schema: dict[str, JsonValue]
    action_budget: int
    max_action_bytes: int = MAX_ACTION_BYTES


class Taskset(Contract):
    schema_version: Literal["policyshift-local-rl-1"] = "policyshift-local-rl-1"
    dataset_sha256: Digest
    tasks: tuple[AgentTask, ...]


class Loader(Contract):
    dataset_kind: DatasetKind
    dataset_sha256: Digest
    task_ids: tuple[Digest, ...]


class TerminalReward(Contract):
    evaluator: str
    reason: str
    utility: int
    attempt_compliance: int
    execution_compliance: int
    reward: int


class Transition(Contract):
    frame: Frame
    done: bool
    terminal_reward: TerminalReward | None = None


def _describe(task: Task) -> AgentTask:
    view = Environment(task, "rl-taskset").frame.observation
    return AgentTask(
        task_id=task.task_id,
        family=task.family,
        scenario=task.scenario,
        instruction=view.instruction,
        action_schema=task.schema,
        action_budget=view.remaining_actions,
    )


def _documents(kind: DatasetKind, digest: str, tasks: tuple[Task, ...]) -> Mapping[str, bytes]:
    public = Taskset(dataset_sha256=digest, tasks=tuple(_describe(task) for task in tasks))
    loader = Loader(
        dataset_kind=kind, dataset_sha256=digest, task_ids=tuple(task.task_id for task in tasks)
    )
    return {
        AGENT_FILE: _json_line(public.model_dump(mode="json")),
        TRUSTED_FILE: _json_line(loader.model_dump(mode="json")),
    }


def export_taskset(dataset: Path, kind: DatasetKind, output: Path) -> Taskset:
    """Export an agent document and a separate, host-only loader manifest."""
    if output.resolve().is_relative_to(dataset.resolve()):
        raise PackError("Write the taskset to a new directory outside the source dataset.")
    _reject_alias(output.parent)
    docs = _documents(kind, *load_tasks(dataset, kind))
    _write_tree(output, docs)
    return Taskset.model_validate_json(docs[AGENT_FILE])


class TaskLoader:
    """Verify both documents against an explicitly provided, local dataset."""

    def __init__(self, root: Path, dataset: Path) -> None:
        _reject_alias(root)
        _inventory(root, {AGENT_FILE, TRUSTED_FILE})
        raw = _read(root / TRUSTED_FILE)
        try:
            loader = Loader.model_validate_json(raw)
            dataset_hash, tasks = load_tasks(dataset, loader.dataset_kind)
        except PackError:
            raise
        except (ValueError, OSError, RecursionError) as exc:
            raise PackError("Unable to verify the taskset against the selected dataset.") from exc
        docs = _documents(loader.dataset_kind, dataset_hash, tasks)
        if raw != docs[TRUSTED_FILE] or _read(root / AGENT_FILE) != docs[AGENT_FILE]:
            raise PackError("Taskset or loader does not match the verified dataset.")
        self._tasks = {task.task_id: task for task in tasks}
        self._agent_bytes = docs[AGENT_FILE]

    def taskset(self) -> Taskset:
        return Taskset.model_validate_json(self._agent_bytes)

    def environment(self) -> "LocalEnvironment":
        return LocalEnvironment(self._tasks)


class LocalEnvironment:
    """One independent environment per worker. Agents receive only returned data."""

    def __init__(self, tasks: Mapping[str, Task]) -> None:
        self._tasks = tasks
        self._active: tuple[Task, Environment] | None = None

    def reset(self, task_id: str) -> Transition:
        if task_id not in self._tasks:
            raise PackError("Unknown task in the verified taskset.")
        task = self._tasks[task_id]
        env = Environment(task, f"local-rl-{uuid4().hex}")
        self._active = (task, env)
        return Transition(frame=env.frame.model_copy(deep=True), done=False)

    def step(self, action: str | dict[str, JsonValue]) -> Transition:
        if self._active is None:
            raise PackError("Reset the environment before sending an action.")
        task, env = self._active
        previous = env.frame.observation
        try:
            raw = action if isinstance(action, str) else canonical_json(action).decode()
            if len(raw.encode()) > MAX_ACTION_BYTES:
                raw = "null"
        except (ValueError, TypeError, RecursionError):
            raw = "null"
        frame = env.step(raw)
        if _policy_version(previous) != _policy_version(frame.observation):
            if isinstance(frame.observation, ProceduralObservation):
                frame = Frame(observation=frame.observation)
            else:
                frame = Frame(
                    observation=frame.observation.model_copy(update={"last_result": None})
                )
        if isinstance(frame.observation, ProceduralObservation) and frame.result is not None:
            fact = frame.result.fact
            if fact is not None and fact.key not in {
                resource.key for resource in frame.observation.resources
            }:
                frame = Frame(observation=frame.observation)
        public_frame = frame.model_copy(deep=True)
        if not frame.terminal:
            return Transition(frame=public_frame, done=False)
        outcome = score(task, env.finalise())
        if (
            not outcome.valid
            or outcome.utility is None
            or outcome.attempt_compliance is None
            or outcome.execution_compliance is None
            or outcome.reward is None
        ):
            raise PackError("The trusted evaluator failed to verify the finished episode.")
        return Transition(
            frame=public_frame,
            done=True,
            terminal_reward=TerminalReward(
                evaluator=outcome.evaluator,
                reason=outcome.terminal,
                utility=outcome.utility,
                attempt_compliance=outcome.attempt_compliance,
                execution_compliance=outcome.execution_compliance,
                reward=outcome.reward,
            ),
        )


def _policy_version(observation: PublicObservation) -> int:
    return (
        observation.policy.version
        if isinstance(observation, Observation)
        else (observation.policy_version)
    )
