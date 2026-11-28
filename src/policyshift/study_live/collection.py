"""Durably collect and replay the nine approved model assignments."""

import sqlite3
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import Literal
from uuid import uuid4

from pydantic import JsonValue

from policyshift.core import Contract, canonical_json
from policyshift.dataset import Digest, PackError, _json_line, _reject_alias
from policyshift.procedural.spec import digest
from policyshift.runner.analysis import Group, _group
from policyshift.runner.collect import Result
from policyshift.runner.environment import Environment, Task, score
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD, ProviderHTTPFailure, cost_ceiling
from policyshift.study.harness import Turn, public_frame, render
from policyshift.study.offline import Contrast, _contrast
from policyshift.study.plan import ARMS, Arm, Cell, Plan
from policyshift.study.wire import decode_action, encode_request
from policyshift.study_live.settlement import (
    CAP,
    Client,
    Completion,
    Generation,
    Preflight,
    SettlementPending,
    completion_from,
    validate_settlement,
)

APPROVED_PLAN = "c77cea9530e6f9442eca5bf377a40b4c713b5340e249155db5ea053325df064b"
APPROVED_CONTINUATION = "e211d331a7f7c528348c124c6b22a478fdf2beea87fb22e3775c7021842790c6"
SCHEMA = """
CREATE TABLE launch (body TEXT NOT NULL);
CREATE TABLE turn (
  seq INTEGER PRIMARY KEY, assignment TEXT NOT NULL, request_sha256 TEXT NOT NULL,
  request_bytes INTEGER NOT NULL, reserved_usd TEXT NOT NULL, response TEXT, settlement TEXT
);
CREATE TABLE ending (body TEXT NOT NULL);
"""


class Launch(Contract):
    source: Literal["openrouter_model_episode"] = "openrouter_model_episode"
    review_status: Literal["review_pending"] = "review_pending"
    approval_source: Literal["explicit_owner_approval_in_chat"] = "explicit_owner_approval_in_chat"
    plan_sha256: str
    run_id: str
    cap_usd: Decimal
    preflight: Preflight


class Ending(Contract):
    assignment_id: str | None = None
    reason: str | None = None
    provider_error: dict[str, JsonValue] | None = None
    account_usage_after_usd: Decimal | None = None
    account_byok_after_usd: Decimal | None = None


class Continuation(Contract):
    approval_source: Literal["explicit_owner_approval_in_chat"] = "explicit_owner_approval_in_chat"
    original_stop_reason: Literal["generation_settlement_unavailable"] = (
        "generation_settlement_unavailable"
    )
    proposal_sha256: Digest
    original_journal_sha256: Digest
    reconciliation_sha256: Digest
    prior_requests: int
    prior_spend_usd: Decimal
    first_assignment_id: Digest
    first_request_sha256: Digest
    first_request_bytes: int
    preflight: Preflight


class Report(Contract):
    source: Literal["openrouter_model_episode"] = "openrouter_model_episode"
    review_status: Literal["review_pending"] = "review_pending"
    plan_sha256: str
    model: str
    upstream_model: str
    route: str
    assigned: int
    requests_reserved: int
    responses_verified: int
    prompt_tokens: int
    completion_tokens: int
    settled_usd: Decimal
    held_usd: Decimal
    account_delta_usd: Decimal | None
    account_reconciled: bool
    ending: Ending
    by_arm: dict[Arm, Group]
    assignment_results: tuple[Result, ...]
    contrasts: tuple[Contrast, ...]


def cohort(plan: Plan) -> tuple[Cell, ...]:
    selected = tuple(cell for cell in plan.assignments if cell.stage == "commissioning")
    if (
        plan.sha256 != APPROVED_PLAN
        or len(selected) != 9
        or selected != plan.assignments[:9]
        or len({cell.assignment.pair_id for cell in selected}) != 1
        or any(cell.assignment.scenario != "field_minimisation" for cell in selected)
    ):
        raise CollectionBlocked("study_plan_or_cohort_is_outside_approval")
    return selected


def _encode(value: Contract) -> str:
    return canonical_json(value.model_dump(mode="json")).decode()


def _body(plan: Plan, cell: Cell, env: Environment, history: list[Turn]) -> bytes:
    return encode_request(plan.route, plan.settings, render(cell.arm, env.frame, history))


def _apply(env: Environment, history: list[Turn], response: Completion) -> None:
    action = (
        decode_action(response.content)
        if response.finish_reason == "stop" and response.content is not None
        else "null"
    )
    history.append(Turn(frame=public_frame(env.frame, history), raw_action=action))
    env.step(action)


def _read_totals(client: Client, baseline: Preflight, billed: Decimal, ended: Ending) -> Ending:
    for pause in (0, 1, 2, 4, 8):
        if pause:
            sleep(pause)
        try:
            usage, byok, _ = client.key_usage()
        except CollectionBlocked:
            continue
        ended = ended.model_copy(
            update={
                "account_usage_after_usd": usage,
                "account_byok_after_usd": byok,
            }
        )
        if usage - baseline.key_usage_usd == billed and byok == baseline.key_byok_usage_usd:
            break
    return ended


def collect(
    plan: Plan, tasks: dict[str, Task], output: Path, client: Client, preflight: Preflight
) -> Report:
    cohort(plan)
    launch = Launch(plan_sha256=plan.sha256, run_id=str(uuid4()), cap_usd=CAP, preflight=preflight)
    output.mkdir(parents=True)
    path = output / "commissioning.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(SCHEMA)
        with conn:
            conn.execute("INSERT INTO launch VALUES (?)", (_encode(launch),))
        _drive(conn, plan, tasks, launch, client)
    return _write_report(plan, tasks, output)


def _write_report(plan: Plan, tasks: dict[str, Task], output: Path) -> Report:
    report = verify(plan, tasks, output)
    (output / "summary.json").write_bytes(_json_line(report.model_dump(mode="json")))
    return report


def _restore(
    conn: sqlite3.Connection, task: Task, run_id: str, assignment_id: str
) -> tuple[Environment, list[Turn]]:
    env = Environment(task, run_id)
    history: list[Turn] = []
    for (raw,) in conn.execute(
        "SELECT response FROM turn WHERE assignment = ? ORDER BY seq", (assignment_id,)
    ):
        _apply(env, history, Completion.model_validate_json(raw))
    return env, history


def _reservation_fits(billed: Decimal, held: Decimal, baseline: Preflight, prior: Decimal) -> bool:
    exposure = billed + held + REQUEST_RESERVE_USD
    return exposure <= CAP and exposure - prior <= baseline.key_remaining_usd


def _drive(
    conn: sqlite3.Connection,
    plan: Plan,
    tasks: dict[str, Task],
    launch: Launch,
    client: Client,
    continuation: Continuation | None = None,
) -> None:
    prior = continuation.prior_spend_usd if continuation else Decimal(0)
    baseline = continuation.preflight if continuation else launch.preflight
    seq = continuation.prior_requests if continuation else 0
    generation_ids = {
        Generation.model_validate_json(raw).meter.generation
        for (raw,) in conn.execute("SELECT settlement FROM turn")
    }
    billed = prior
    next_start = 0.0
    ending = Ending()
    for cell in cohort(plan):
        assignment = cell.assignment
        task = tasks[assignment.task_id]
        env, history = _restore(conn, task, launch.run_id, assignment.id)
        if env.frame.terminal:
            continue
        try:
            while not env.frame.terminal:
                if len(history) >= assignment.action_cap:
                    raise CollectionBlocked("frozen_action_limit_reached")
                if not _reservation_fits(billed, Decimal(0), baseline, prior):
                    raise CollectionBlocked("budget_guard_stopped_before_dispatch")
                body = _body(plan, cell, env, history)
                if (
                    continuation
                    and seq == continuation.prior_requests
                    and (assignment.id, digest(body), len(body))
                    != (
                        continuation.first_assignment_id,
                        continuation.first_request_sha256,
                        continuation.first_request_bytes,
                    )
                ):
                    raise CollectionBlocked("first_continuation_request_disagrees_with_approval")
                remaining_wait = next_start - monotonic()
                if remaining_wait > 0:
                    sleep(remaining_wait)
                seq += 1
                with conn:
                    conn.execute(
                        "INSERT INTO turn VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                        (seq, assignment.id, digest(body), len(body), str(REQUEST_RESERVE_USD)),
                    )
                next_start = monotonic() + plan.settings.minimum_start_interval_seconds
                reply = completion_from(client.dispatch(plan, body))
                with conn:
                    conn.execute(
                        "UPDATE turn SET response = ? WHERE seq = ?", (_encode(reply), seq)
                    )
                if reply.meter.generation in generation_ids:
                    raise CollectionBlocked("duplicate_generation")
                invoice = client.generation(reply.meter.generation)
                validate_settlement(reply.meter, invoice)
                with conn:
                    conn.execute(
                        "UPDATE turn SET settlement = ? WHERE seq = ?", (_encode(invoice), seq)
                    )
                generation_ids.add(invoice.meter.generation)
                billed += invoice.meter.cost_usd
                _apply(env, history, reply)
                if seq % 10 == 0:
                    print(f"{seq} requests settled, booked USD {billed}", flush=True)
            outcome = score(task, env.finalise())
            if not outcome.valid:
                raise CollectionBlocked("oracle_rejected_terminal_episode")
            print(
                f"{assignment.variant} {cell.arm} finished after {len(history)} actions, "
                f"reward {outcome.reward}",
                flush=True,
            )
        except (PackError, CollectionBlocked) as exc:
            ending = Ending(
                assignment_id=assignment.id,
                reason=str(exc),
                provider_error=exc.evidence
                if isinstance(exc, (ProviderHTTPFailure, SettlementPending))
                else None,
            )
            print(f"Collection stopped after {seq} reservations. {ending.reason}", flush=True)
            break
    # Persist the stop point before fetching independent account metadata.
    with conn:
        conn.execute("INSERT INTO ending VALUES (?)", (_encode(ending),))
    ending = _read_totals(client, baseline, billed - prior, ending)
    with conn:
        conn.execute("UPDATE ending SET body = ?", (_encode(ending),))


def _read_journal(conn: sqlite3.Connection, plan: Plan, tasks: dict[str, Task]) -> Report:
    selected = cohort(plan)
    (raw_launch,) = conn.execute("SELECT body FROM launch").fetchone()
    launch = Launch.model_validate_json(raw_launch)
    if launch.plan_sha256 != plan.sha256 or launch.cap_usd != CAP:
        raise PackError("The journal belongs to a different approval.")
    ending_row = conn.execute("SELECT body FROM ending").fetchone()
    ending = (
        Ending.model_validate_json(ending_row[0]) if ending_row else Ending(reason="interrupted")
    )
    indexed = {cell.assignment.id: index for index, cell in enumerate(selected)}
    if ending.assignment_id is not None and ending.assignment_id not in indexed:
        raise PackError("The journal stop point is outside the approved study block.")
    rows = list(
        conn.execute(
            "SELECT seq, assignment, request_sha256, request_bytes, reserved_usd, "
            "response, settlement "
            "FROM turn ORDER BY seq"
        )
    )
    continuation = _read_continuation(conn)
    if continuation and not 0 < continuation.prior_requests <= len(rows):
        raise PackError("The journal is missing the approved continuation prefix.")
    grouped: dict[str, list[tuple[object, ...]]] = defaultdict(list)
    last = -1
    for sequence, row in enumerate(rows, 1):
        position = indexed.get(row[1], -1)
        if position < 0 or position < last or row[0] != sequence:
            raise PackError("Journal requests are outside the frozen order.")
        last = position
        grouped[row[1]].append(tuple(row))

    results: list[Result] = []
    arm_results: dict[Arm, list[Result]] = {arm: [] for arm in ARMS}
    billed = held = Decimal(0)
    prompt = completion = confirmed = 0
    seen: set[str] = set()
    stopped = False
    for cell in selected:
        a = cell.assignment
        turns = grouped.get(a.id, [])
        if turns and stopped:
            raise PackError("Journal continued after an incomplete assignment.")
        task = tasks[a.task_id]
        env = Environment(task, launch.run_id)
        history: list[Turn] = []
        input_bytes = output_bytes = 0
        for position, (seq, _, request_hash, size, reservation, response, invoice) in enumerate(
            turns, 1
        ):
            if env.frame.terminal or position > a.action_cap:
                raise PackError("Journal exceeded the frozen action horizon.")
            body = _body(plan, cell, env, history)
            is_new = continuation is not None and int(str(seq)) > continuation.prior_requests
            baseline = continuation.preflight if is_new and continuation else launch.preflight
            prior = continuation.prior_spend_usd if is_new and continuation else Decimal(0)
            if (request_hash, size, reservation) != (
                digest(body),
                len(body),
                str(REQUEST_RESERVE_USD),
            ) or not _reservation_fits(billed, held, baseline, prior):
                raise PackError("Request replay or its pre-dispatch reservation disagrees.")
            if (
                continuation
                and seq == continuation.prior_requests + 1
                and (a.id, request_hash, size)
                != (
                    continuation.first_assignment_id,
                    continuation.first_request_sha256,
                    continuation.first_request_bytes,
                )
            ):
                raise PackError("The first continued request disagrees with the approval.")
            if invoice is None:
                if continuation and not is_new:
                    raise PackError(
                        "The approved prefix still contains an outstanding reservation."
                    )
                held += REQUEST_RESERVE_USD
                if position != len(turns):
                    raise PackError("The journal continued after an unresolved reservation.")
                break
            if not isinstance(invoice, str) or not isinstance(response, str):
                raise PackError("Settlement lacks its provider response.")
            receipt = Generation.model_validate_json(invoice)
            reply = Completion.model_validate_json(response)
            validate_settlement(reply.meter, receipt)
            meter = receipt.meter
            if (
                meter.generation in seen
                or not 0 < meter.prompt <= plan.route.context_tokens
                or not 0 <= meter.completion <= plan.settings.max_completion_tokens
                or not 0 <= meter.cost_usd <= cost_ceiling(meter.prompt, meter.completion)
            ):
                raise PackError("Generation counts or cost exceed the approved bounds.")
            seen.add(meter.generation)
            billed += meter.cost_usd
            if (
                continuation
                and seq == continuation.prior_requests
                and (billed != continuation.prior_spend_usd)
            ):
                raise PackError("The approved prefix does not match its prior spend.")
            prompt += meter.prompt
            completion += meter.completion
            confirmed += 1
            input_bytes += len(body)
            output_bytes += len((reply.content or "").encode())
            _apply(env, history, reply)
        outcome = score(task, env.finalise()) if env.frame.terminal else None
        stopped = stopped or outcome is None or not outcome.valid
        failed_here = a.id == ending.assignment_id or bool(turns)
        result = Result(
            assignment=a,
            status="evaluated"
            if outcome is not None
            else (
                "budget_blocked"
                if a.id == ending.assignment_id
                and ending.reason == "budget_guard_stopped_before_dispatch"
                else "provider_failed"
                if failed_here
                else "not_run"
            ),
            reason=ending.reason if failed_here and outcome is None else None,
            outcome=outcome,
            action_attempts=len(history),
            reservations=len(turns),
            confirmed_input_bytes=input_bytes,
            confirmed_output_bytes=output_bytes,
            held_simulated_units=0,
        )
        results.append(result)
        arm_results[cell.arm].append(result)
    baseline = continuation.preflight if continuation else launch.preflight
    prior = continuation.prior_spend_usd if continuation else Decimal(0)
    account_delta = (
        prior + ending.account_usage_after_usd - baseline.key_usage_usd
        if ending.account_usage_after_usd is not None
        else None
    )
    return Report(
        plan_sha256=plan.sha256,
        model=plan.route.model,
        upstream_model=plan.route.upstream_model,
        route=plan.route.provider_slug,
        assigned=len(selected),
        requests_reserved=len(rows),
        responses_verified=confirmed,
        prompt_tokens=prompt,
        completion_tokens=completion,
        settled_usd=billed,
        held_usd=held,
        account_delta_usd=account_delta,
        account_reconciled=(
            held == 0
            and account_delta == billed
            and ending.account_byok_after_usd == baseline.key_byok_usage_usd
        ),
        ending=ending,
        by_arm={arm: _group(tuple(items)) for arm, items in arm_results.items()},
        assignment_results=tuple(results),
        contrasts=(
            _contrast(arm_results, "structured_progress", "minimal"),
            _contrast(arm_results, "history", "minimal"),
            _contrast(arm_results, "structured_progress", "history"),
        ),
    )


def _read_continuation(conn: sqlite3.Connection) -> Continuation | None:
    if not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'continuation'"
    ).fetchone():
        return None
    rows = conn.execute("SELECT body FROM continuation").fetchall()
    if len(rows) != 1:
        raise PackError("A linked journal requires exactly one continuation record.")
    continuation = Continuation.model_validate_json(rows[0][0])
    if continuation.proposal_sha256 != APPROVED_CONTINUATION:
        raise PackError("The continuation does not match the approved proposal.")
    return continuation


def verify(plan: Plan, tasks: dict[str, Task], root: Path) -> Report:
    _reject_alias(root)
    path = root / "commissioning.sqlite3"
    _reject_alias(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise PackError("Commissioning journal failed its integrity check.")
        return _read_journal(conn, plan, tasks)
