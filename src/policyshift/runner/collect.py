"""Collect one immutable offline plan and verify its journal without a provider."""

from collections import defaultdict
from pathlib import Path
from typing import Literal

from policyshift.core import Contract, canonical_json
from policyshift.dataset import PackError
from policyshift.procedural.spec import digest
from policyshift.runner.environment import Environment, Outcome, Task, same_execution, score
from policyshift.runner.interface import HistoryTurn, MockProvider, Provider, Request, request_for
from policyshift.runner.ledger import (
    Entry,
    Ledger,
    encode,
    open_ledger,
    reserve_quote,
    settlement,
    writer_lock,
)
from policyshift.runner.plan import Assignment, Plan

type RunStatus = Literal[
    "evaluated", "provider_failed", "interrupted", "budget_blocked", "in_progress", "not_run"
]


class Result(Contract):
    assignment: Assignment
    status: RunStatus
    reason: str | None = None
    outcome: Outcome | None = None
    episode_sha256: str | None = None
    action_attempts: int
    reservations: int
    confirmed_input_bytes: int
    confirmed_output_bytes: int
    held_simulated_units: int


def _request(
    plan: Plan,
    run_id: str,
    assignment: Assignment,
    task: Task,
    env: Environment,
    previous: list[HistoryTurn],
) -> Request:
    settings = plan.settings
    return request_for(
        run_id,
        assignment.id,
        settings.behavior,
        settings.harness,
        settings.limits,
        task.schema,
        env.frame,
        previous,
    )


def _apply(env: Environment, previous: list[HistoryTurn], raw: str) -> None:
    previous.append(HistoryTurn(frame=env.frame, raw_action=raw))
    env.step(raw)


def _rebuild(
    plan: Plan, run_id: str, assignment: Assignment, task: Task, entries: tuple[Entry, ...]
) -> tuple[Environment, list[HistoryTurn]]:
    env = Environment(task, run_id)
    history: list[HistoryTurn] = []
    for turn, row in enumerate(entries, 1):
        if row.turn != turn or turn > assignment.action_cap or env.frame.terminal:
            raise PackError("Journal action horizon or turn order disagrees with the frozen task.")
        request = _request(plan, run_id, assignment, task, env, history)
        if row.request_id != request.request_id or row.body != encode(request):
            raise PackError("Saved request differs from the independently replayed public turn.")
        if row.status != "ok":
            if turn != len(entries):
                raise PackError("Unexpected turns after a failed request.")
            break
        reply = row.reply
        if reply is None or reply.raw_action is None:
            raise PackError("A settled action is missing its provider reply.")
        _apply(env, history, reply.raw_action)
    return env, history


def _ledger_rows(plan: Plan, ledger: Ledger) -> dict[str, tuple[Entry, ...]]:
    positions = {assignment.id: index for index, assignment in enumerate(plan.assignments)}
    groups: dict[str, list[Entry]] = defaultdict(list)
    prior_units, last_position = 0, -1
    stopped = False
    for sequence, row in enumerate(ledger.entries(), 1):
        position = positions.get(row.assignment, -1)
        if position < 0 or position < last_position or row.seq != sequence or stopped:
            raise PackError("Request journal has an unexpected reservation or order.")
        quote, blocked = reserve_quote(row.body, prior_units, plan.settings.limits)
        reply = row.reply
        if blocked:
            correct = row.status == "blocked" and row.reason == blocked and reply is None
        elif reply is not None:
            correct = row.raw_reply == encode(reply) and (row.status, row.reason) == settlement(
                row.request_id, reply, plan.settings.limits
            )
        else:
            correct = (row.status, row.reason) in {
                ("reserved", None),
                ("unknown", "interrupted"),
                ("unknown", "provider_exception"),
            }
        if not correct or row.reservation != quote or row.settled_units != row.debited:
            raise PackError("Request reservation or settlement disagrees with the frozen budget.")
        last_position = position
        prior_units += row.settled_units + row.held_units
        stopped = row.status != "ok"
        groups[row.assignment].append(row)
    return {assignment: tuple(rows) for assignment, rows in groups.items()}


def _read(
    plan: Plan, tasks: dict[str, Task], ledger: Ledger
) -> tuple[tuple[Result, ...], dict[str, tuple[Entry, ...]]]:
    groups = _ledger_rows(plan, ledger)
    episodes = ledger.episodes()
    if not episodes.keys() <= groups.keys():
        raise PackError("Unexpected episode in the run journal.")
    results = []
    stopped = False
    for assignment in plan.assignments:
        entries = groups.get(assignment.id, ())
        raw = episodes.get(assignment.id)
        if entries and stopped:
            raise PackError("Collection continued after an unfinished assignment.")
        task = tasks[assignment.task_id]
        outcome, reason, episode_digest = None, None, None
        status: RunStatus = "not_run"
        if entries:
            env, _ = _rebuild(plan, ledger.run_id, assignment, task, entries)
            last = entries[-1]
            if raw is not None:
                episode = task.decode_episode(raw)
                if (
                    raw != canonical_json(episode.model_dump(mode="json")).decode()
                    or last.status != "ok"
                    or not env.frame.terminal
                    or not same_execution(episode, env.finalise())
                ):
                    raise PackError("Saved terminal evidence disagrees with independent replay.")
                status = "evaluated"
                outcome = score(task, episode)
                episode_digest = digest(raw.encode())
            elif last.status == "ok":
                status = "in_progress"
            elif last.status == "blocked":
                status, reason = "budget_blocked", last.reason
            elif last.status == "reserved" or last.reason == "interrupted":
                status, reason = "interrupted", "unsettled_reservation"
            else:
                status, reason = "provider_failed", last.reason or "provider_rejected"
        stopped = stopped or status != "evaluated"
        confirmed = tuple(row for row in entries if row.status in ("ok", "rejected"))
        results.append(
            Result(
                assignment=assignment,
                status=status,
                reason=reason,
                outcome=outcome,
                episode_sha256=episode_digest,
                action_attempts=sum(row.status == "ok" for row in entries),
                reservations=sum(row.status != "blocked" for row in entries),
                confirmed_input_bytes=sum(row.input_bytes for row in confirmed),
                confirmed_output_bytes=sum(row.output_bytes for row in confirmed),
                held_simulated_units=sum(row.held_units for row in entries),
            )
        )
    return tuple(results), groups


def verify(plan: Plan, tasks: dict[str, Task], root: Path) -> tuple[str, tuple[Result, ...]]:
    with open_ledger(root, plan.sha256, readonly=True) as ledger:
        rows, _ = _read(plan, tasks, ledger)
        return ledger.run_id, rows


def collect(
    plan: Plan,
    tasks: dict[str, Task],
    root: Path,
    *,
    resume: bool = False,
    provider: Provider | None = None,
) -> tuple[str, tuple[Result, ...]]:
    if not resume:
        root.mkdir(parents=True)
    mock = MockProvider() if provider is None else provider
    with writer_lock(root), open_ledger(root, plan.sha256, initialize=not resume) as ledger:
        results, groups = _read(plan, tasks, ledger)
        for row in results:
            assignment = row.assignment
            if row.status == "evaluated":
                continue
            existing = groups.get(assignment.id, ())
            if row.status == "interrupted" and existing[-1].status == "reserved":
                ledger.settle(existing[-1].seq, "unknown", "interrupted", None)
                break
            if row.status not in ("not_run", "in_progress"):
                break
            task = tasks[assignment.task_id]
            env, history = _rebuild(plan, ledger.run_id, assignment, task, existing)
            while not env.frame.terminal:
                request = _request(plan, ledger.run_id, assignment, task, env, history)
                sequence, blocked = ledger.reserve(
                    assignment.id, len(history) + 1, request, plan.settings.limits
                )
                if blocked:
                    break
                try:
                    reply = mock.send(request)
                except Exception:
                    ledger.settle(sequence, "unknown", "provider_exception", None)
                    break
                status, reason = settlement(request.request_id, reply, plan.settings.limits)
                ledger.settle(sequence, status, reason, reply)
                if status != "ok":
                    break
                if reply.raw_action is None:
                    raise PackError("Successful provider reply is missing its action.")
                _apply(env, history, reply.raw_action)
            if not env.frame.terminal:
                break
            raw = canonical_json(env.finalise().model_dump(mode="json")).decode()
            ledger.save(assignment.id, raw)
    return verify(plan, tasks, root)
