"""Exercise the frozen matrix with synthetic replies and independently replay its evidence."""

import json
from pathlib import Path
from statistics import mean
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from policyshift.core import Contract
from policyshift.dataset import (
    Digest,
    FileReceipt,
    PackError,
    _inventory,
    _json_line,
    _read,
    _reject_alias,
    _write_tree,
)
from policyshift.procedural.pack import receipts
from policyshift.procedural.runtime import Episode
from policyshift.procedural.spec import digest
from policyshift.runner.analysis import Group, Matched, _blocks, _group, _matched
from policyshift.runner.collect import Result
from policyshift.runner.environment import Environment, Task, same_execution, score
from policyshift.study.harness import Input, Turn, public_frame, render, synthetic_reply
from policyshift.study.plan import ARMS, Arm, Cell, Plan
from policyshift.study.wire import decode_action, encode_request


class Receipt(Contract):
    request_sha256: Digest
    request_bytes: Annotated[int, Field(gt=0)]
    fixture_reply: str | None


class Evidence(Contract):
    assignment_id: Digest
    turns: tuple[Receipt, ...]
    episode: Episode | None


class Run(Contract):
    schema_version: Literal["m14-v1"] = "m14-v1"
    trajectory_source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    run_id: str
    plan_sha256: Digest
    simulated_unknown_at: Annotated[int, Field(gt=0)] | None
    files: tuple[FileReceipt, ...]


class Contrast(Contract):
    left: Arm
    right: Arm
    assigned_worlds: int
    complete_worlds: int
    reward_difference: float | None


class Summary(Contract):
    trajectory_source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    approval_status: Literal["pending"] = "pending"
    review_status: Literal["review_pending"] = "review_pending"
    plan_sha256: Digest
    run_id: str
    assigned: int
    score_valid: int
    by_arm: dict[Arm, Group]
    variant_differences_by_arm: dict[Arm, Matched]
    contrasts: tuple[Contrast, ...]
    rendered_requests: int
    unanswered_fixture_requests: int
    max_request_bytes_by_arm: dict[Arm, int | None]
    actual_spend_usd_micros: Literal[0] = 0
    paid_requests: Literal[0] = 0
    paid_request_admitted: Literal[False] = False
    hypothetical_unresolved_usd_micros: int


def quote_fits(approved: int, confirmed: int, unresolved: int, quote: int) -> bool:
    if min(approved, confirmed, unresolved) < 0 or quote <= 0:
        raise ValueError("Cost accounting requires nonnegative totals and a positive reservation.")
    return confirmed + unresolved + quote <= approved


def _body(plan: Plan, cell: Cell, env: Environment, history: list[Turn]) -> bytes:
    return encode_request(plan.route, plan.settings, render(cell.arm, env.frame, history))


def _apply(env: Environment, history: list[Turn], raw: str) -> None:
    action = decode_action(raw)
    history.append(Turn(frame=public_frame(env.frame, history), raw_action=action))
    env.step(action)


def _collect(
    plan: Plan, tasks: dict[str, Task], run_id: str, fail_at: int | None
) -> dict[str, Evidence]:
    output = {}
    turn_number = 0
    failed = False
    for cell in plan.assignments:
        assignment = cell.assignment
        env = Environment(tasks[assignment.task_id], run_id)
        history: list[Turn] = []
        turns = []
        while not env.frame.terminal:
            turn_number += 1
            body = _body(plan, cell, env, history)
            reply = None
            if turn_number != fail_at:
                user = json.loads(body)["messages"][1]["content"]
                reply = synthetic_reply(Input.model_validate_json(user))
            turns.append(
                Receipt(request_sha256=digest(body), request_bytes=len(body), fixture_reply=reply)
            )
            if reply is None:
                failed = True
                break
            _apply(env, history, reply)
        episode = env.finalise() if env.frame.terminal else None
        if episode is not None and not isinstance(episode, Episode):
            raise PackError("Study episode has the wrong runtime provenance.")
        output[assignment.id] = Evidence(
            assignment_id=assignment.id, turns=tuple(turns), episode=episode
        )
        if failed:
            break
    if fail_at is not None and not failed:
        raise PackError("The requested synthetic failure turn is outside this run.")
    return output


def _verify_cell(
    plan: Plan, cell: Cell, task: Task, known: Evidence, run_id: str
) -> tuple[Result, bool]:
    env = Environment(task, run_id)
    history: list[Turn] = []
    unknown = False
    for turn in known.turns:
        if env.frame.terminal or unknown or len(history) >= cell.assignment.action_cap:
            raise PackError("A saved turn follows the allowed execution horizon.")
        body = _body(plan, cell, env, history)
        if (turn.request_sha256, turn.request_bytes) != (digest(body), len(body)):
            raise PackError("A saved request differs from its independently replayed public turn.")
        if turn.fixture_reply is None:
            unknown = True
        else:
            _apply(env, history, turn.fixture_reply)
    episode = known.episode
    outcome, episode_sha256 = None, None
    if unknown:
        if episode is not None:
            raise PackError("An unanswered request cannot certify a terminal outcome.")
    else:
        if (
            episode is None
            or not env.frame.terminal
            or episode.trajectory_source != "qa_fixture"
            or not same_execution(episode, env.finalise())
        ):
            raise PackError("The saved synthetic episode disagrees with deterministic replay.")
        outcome = score(task, episode)
        if not outcome.valid:
            raise PackError("The saved synthetic episode failed independent evaluation.")
        episode_sha256 = digest(_json_line(episode.model_dump(mode="json")))
    confirmed = tuple(turn for turn in known.turns if turn.fixture_reply is not None)
    return Result(
        assignment=cell.assignment,
        status="provider_failed" if unknown else "evaluated",
        reason="synthetic_unconfirmed_response" if unknown else None,
        outcome=outcome,
        episode_sha256=episode_sha256,
        action_attempts=len(confirmed),
        reservations=len(known.turns),
        confirmed_input_bytes=sum(turn.request_bytes for turn in confirmed),
        confirmed_output_bytes=sum(len((turn.fixture_reply or "").encode()) for turn in confirmed),
        held_simulated_units=0,
    ), unknown


def _summarise(
    plan: Plan, tasks: dict[str, Task], run: Run, evidence: dict[str, Evidence]
) -> Summary:
    groups: dict[Arm, list[Result]] = {arm: [] for arm in ARMS}
    max_sizes: dict[Arm, int | None] = dict.fromkeys(ARMS)
    rendered = 0
    unknown_at = None
    for cell in plan.assignments:
        assignment = cell.assignment
        saved = evidence.get(assignment.id)
        if saved is None:
            if unknown_at is None:
                raise PackError("The dry-run evidence omits a scheduled assignment.")
            result = Result(
                assignment=assignment,
                status="not_run",
                action_attempts=0,
                reservations=0,
                confirmed_input_bytes=0,
                confirmed_output_bytes=0,
                held_simulated_units=0,
            )
        else:
            if unknown_at is not None or saved.assignment_id != assignment.id or not saved.turns:
                raise PackError("Dry-run evidence has an unexpected assignment or order.")
            result, unknown = _verify_cell(plan, cell, tasks[assignment.task_id], saved, run.run_id)
            rendered += len(saved.turns)
            max_sizes[cell.arm] = max(
                max_sizes[cell.arm] or 0, max(turn.request_bytes for turn in saved.turns)
            )
            if unknown:
                unknown_at = rendered
        groups[cell.arm].append(result)
    if unknown_at != run.simulated_unknown_at:
        raise PackError("The recorded synthetic failure position disagrees with the run.")
    reservation = plan.budget.historical_reserve_per_request_usd_micros
    if quote_fits(plan.budget.approved_usd_micros, 0, 0, reservation):
        raise PackError("This offline plan cannot admit a paid request.")
    return Summary(
        plan_sha256=plan.sha256,
        run_id=run.run_id,
        assigned=len(plan.assignments),
        score_valid=sum(
            row.outcome is not None and row.outcome.valid
            for rows in groups.values()
            for row in rows
        ),
        by_arm={arm: _group(tuple(rows)) for arm, rows in groups.items()},
        variant_differences_by_arm={
            arm: _matched(_blocks(tuple(rows))) for arm, rows in groups.items()
        },
        contrasts=(
            _contrast(groups, "structured_progress", "minimal"),
            _contrast(groups, "history", "minimal"),
            _contrast(groups, "structured_progress", "history"),
        ),
        rendered_requests=rendered,
        unanswered_fixture_requests=int(unknown_at is not None),
        max_request_bytes_by_arm=max_sizes,
        hypothetical_unresolved_usd_micros=reservation if unknown_at is not None else 0,
    )


def _contrast(groups: dict[Arm, list[Result]], left: Arm, right: Arm) -> Contrast:
    other = {row.assignment.task_id: row for row in groups[right]}
    worlds: dict[str, list[int | None]] = {}
    for row in groups[left]:
        left_reward = row.outcome.reward if row.outcome and row.outcome.valid else None
        opposite = other[row.assignment.task_id]
        right_reward = (
            opposite.outcome.reward if opposite.outcome and opposite.outcome.valid else None
        )
        difference = (
            left_reward - right_reward
            if left_reward is not None and right_reward is not None
            else None
        )
        worlds.setdefault(row.assignment.pair_id, []).append(difference)
    complete = [
        mean(diff for diff in values if diff is not None)
        for values in worlds.values()
        if len(values) == 3 and all(diff is not None for diff in values)
    ]
    return Contrast(
        left=left,
        right=right,
        assigned_worlds=len(worlds),
        complete_worlds=len(complete),
        reward_difference=float(mean(complete)) if complete else None,
    )


def execute(
    plan: Plan, tasks: dict[str, Task], output: Path, fail_at: int | None = None
) -> Summary:
    run_id = str(uuid4())
    evidence = _collect(plan, tasks, run_id, fail_at)
    content = {
        f"assignments/{key}.json": _json_line(item.model_dump(mode="json"))
        for key, item in evidence.items()
    }
    run = Run(
        run_id=run_id,
        plan_sha256=plan.sha256,
        simulated_unknown_at=fail_at,
        files=receipts(content),
    )
    summary = _summarise(plan, tasks, run, evidence)
    _write_tree(
        output,
        {
            **content,
            "run.json": _json_line(run.model_dump(mode="json")),
            "summary.json": _json_line(summary.model_dump(mode="json")),
        },
    )
    return summary


def verify(plan: Plan, tasks: dict[str, Task], root: Path) -> Summary:
    _reject_alias(root)
    raw_run = _read(root / "run.json")
    run = Run.model_validate_json(raw_run)
    declared = {entry.path for entry in run.files}
    allowed = {f"assignments/{cell.assignment.id}.json" for cell in plan.assignments}
    if (
        run.plan_sha256 != plan.sha256
        or not declared <= allowed
        or raw_run != _json_line(run.model_dump(mode="json"))
    ):
        raise PackError("Dry-run evidence does not match the frozen study.")
    _inventory(root, declared | {"run.json", "summary.json"})
    raw = {name: _read(root / name) for name in declared}
    if receipts(raw) != run.files:
        raise PackError("Dry-run evidence disagrees with its file receipts.")
    evidence = {Path(name).stem: Evidence.model_validate_json(data) for name, data in raw.items()}
    summary = _summarise(plan, tasks, run, evidence)
    if _read(root / "summary.json") != _json_line(summary.model_dump(mode="json")):
        raise PackError(
            "The saved study report disagrees with the independently replayed evidence."
        )
    return summary
