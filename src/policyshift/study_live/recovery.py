"""Reconcile delayed settlement and prepare the next turn entirely offline."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from policyshift.core import Contract
from policyshift.dataset import Digest, PackError, _json_line, _read, _reject_alias, _write_tree
from policyshift.department_report import Variant
from policyshift.procedural.spec import digest
from policyshift.runner.environment import Task
from policyshift.runner.plan import read_json
from policyshift.smoke.kimi_transport import REQUEST_RESERVE_USD
from policyshift.study.harness import public_frame
from policyshift.study.plan import Arm, Plan
from policyshift.study_live.collection import (
    Ending,
    Launch,
    Report,
    _body,
    _encode,
    _read_journal,
    _restore,
    cohort,
)
from policyshift.study_live.settlement import (
    CAP,
    SETTLEMENT_RETRY_WINDOW_SECONDS,
    Completion,
    Generation,
    validate_settlement,
)

type Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class Receipt(Contract):
    request: Annotated[int, Field(gt=0)]
    generation: str
    reported_cost_usd: Money
    generation_verification: Generation
    key_usage_usd: Money
    key_byok_usage_usd: Money
    key_remaining_usd: Money


class WorkRemaining(Contract):
    assignment_id: Digest
    variant: Variant
    arm: Arm
    actions_replayed: int
    actions_remaining: int


class NextRequest(Contract):
    assignment_id: Digest
    ordinal: int
    logical_action: int
    policy_version: int
    sha256: Digest
    bytes: int


class Proposal(Contract):
    schema_version: Literal["m14-continuation-v1"] = "m14-continuation-v1"
    approval_status: Literal["pending"] = "pending"
    review_status: Literal["review_pending"] = "review_pending"
    frozen_plan_sha256: Digest
    original_journal_sha256: Digest
    reconciliation_sha256: Digest
    original_stop_reason: Literal["generation_settlement_unavailable"] = (
        "generation_settlement_unavailable"
    )
    original_requests: int
    reconciled_request: int
    previous_verified_spend_usd: Money
    prior_unresolved_usd: Literal[0] = 0
    cumulative_cap_usd: Money
    maximum_additional_spend_usd: Money
    last_verified_key_remaining_usd: Money
    per_request_reservation_usd: Money
    first_reservation_fits_recorded_budget: bool
    settlement_retry_window_seconds: int
    maximum_additional_requests: int
    work: tuple[WorkRemaining, ...]
    next_request: NextRequest | None


def prepare(
    plan: Plan, tasks: dict[str, Task], run: Path, reconciliation: Path, output: Path
) -> Proposal:
    if output.resolve().is_relative_to(run.resolve()):
        raise PackError("Choose an output directory outside the original run.")
    with recovered(plan, tasks, run, reconciliation) as (proposal, report, _):
        files = {
            "proposal.json": _json_line(proposal.model_dump(mode="json")),
            "reconciled-summary.json": _json_line(report.model_dump(mode="json")),
        }
        files["SHA256SUMS"] = "".join(
            f"{digest(body)}  {filename}\n" for filename, body in sorted(files.items())
        ).encode()
        _write_tree(output, files)
    return proposal


@contextmanager
def recovered(
    plan: Plan, tasks: dict[str, Task], run: Path, reconciliation: Path
) -> Iterator[tuple[Proposal, Report, sqlite3.Connection]]:
    _reject_alias(run)
    journal = run / "commissioning.sqlite3"
    journal_sha = digest(_read(journal))
    receipt_raw = read_json(reconciliation)
    receipt = Receipt.model_validate_json(receipt_raw)
    selected = cohort(plan)
    with (
        closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as original,
        closing(sqlite3.connect(":memory:")) as copy,
    ):
        if original.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise PackError("Original journal failed its integrity check.")
        original.backup(copy)
        before = _read_journal(copy, plan, tasks)
        if (
            before.ending.reason != "generation_settlement_unavailable"
            or before.held_usd != REQUEST_RESERVE_USD
            or receipt.request != before.requests_reserved
        ):
            raise PackError("This recovery requires the last request to be held for settlement.")
        unsettled = copy.execute(
            "SELECT seq, assignment, response FROM turn WHERE settlement IS NULL"
        ).fetchall()
        if len(unsettled) != 1:
            raise PackError("Recovery requires one unresolved reservation.")
        seq, assignment, raw = unsettled[0]
        if (
            seq != receipt.request
            or assignment != before.ending.assignment_id
            or not isinstance(raw, str)
        ):
            raise PackError("Recovery receipt does not match a saved completion at the stop point.")
        saved = Completion.model_validate_json(raw)
        if (receipt.generation, receipt.reported_cost_usd) != (
            saved.meter.generation,
            saved.meter.cost_usd,
        ):
            raise PackError("Recovery receipt generation or reported charge disagrees.")
        validate_settlement(saved.meter, receipt.generation_verification)
        reconciled_ending = Ending.model_validate(
            {
                **before.ending.model_dump(),
                "account_usage_after_usd": receipt.key_usage_usd,
                "account_byok_after_usd": receipt.key_byok_usage_usd,
            }
        )
        with copy:
            copy.execute(
                "UPDATE turn SET settlement = ? WHERE seq = ?",
                (_encode(receipt.generation_verification), seq),
            )
            copy.execute("UPDATE ending SET body = ?", (_encode(reconciled_ending),))
        report = _read_journal(copy, plan, tasks)
        if (
            not report.account_reconciled
            or report.held_usd != 0
            or report.responses_verified != report.requests_reserved
            or report.settled_usd != before.settled_usd + saved.meter.cost_usd
            or any(
                result.outcome is not None and not result.outcome.valid
                for result in report.assignment_results
            )
        ):
            raise PackError("A resumed budget requires verified charges and independent replay.")
        work = tuple(
            WorkRemaining(
                assignment_id=cell.assignment.id,
                variant=cell.assignment.variant,
                arm=cell.arm,
                actions_replayed=result.action_attempts,
                actions_remaining=cell.assignment.action_cap - result.action_attempts,
            )
            for cell, result in zip(selected, report.assignment_results, strict=True)
            if result.outcome is None
        )
        first = (
            _next_request(copy, plan, tasks, work[0], report.requests_reserved) if work else None
        )
        if digest(_read(journal)) != journal_sha:
            raise PackError("Original journal changed during read-only recovery.")
        remaining = CAP - report.settled_usd
        proposal = Proposal(
            frozen_plan_sha256=plan.sha256,
            original_journal_sha256=journal_sha,
            reconciliation_sha256=digest(receipt_raw),
            original_requests=report.requests_reserved,
            reconciled_request=receipt.request,
            previous_verified_spend_usd=report.settled_usd,
            cumulative_cap_usd=CAP,
            maximum_additional_spend_usd=remaining,
            last_verified_key_remaining_usd=receipt.key_remaining_usd,
            per_request_reservation_usd=REQUEST_RESERVE_USD,
            first_reservation_fits_recorded_budget=(
                first is not None
                and REQUEST_RESERVE_USD <= min(remaining, receipt.key_remaining_usd)
            ),
            settlement_retry_window_seconds=SETTLEMENT_RETRY_WINDOW_SECONDS,
            maximum_additional_requests=sum(item.actions_remaining for item in work),
            work=work,
            next_request=first,
        )
        yield proposal, report, copy


def _next_request(
    conn: sqlite3.Connection,
    plan: Plan,
    tasks: dict[str, Task],
    pending: WorkRemaining,
    requests: int,
) -> NextRequest:
    cell = next(cell for cell in cohort(plan) if cell.assignment.id == pending.assignment_id)
    (raw_launch,) = conn.execute("SELECT body FROM launch").fetchone()
    launch = Launch.model_validate_json(raw_launch)
    env, history = _restore(
        conn, tasks[cell.assignment.task_id], launch.run_id, pending.assignment_id
    )
    if (
        env.frame.terminal
        or pending.actions_remaining <= 0
        or len(history) != pending.actions_replayed
    ):
        raise PackError("The proposed next turn disagrees with the recovered state.")
    body = _body(plan, cell, env, history)
    return NextRequest(
        assignment_id=pending.assignment_id,
        ordinal=requests + 1,
        logical_action=len(history) + 1,
        policy_version=public_frame(env.frame, history).observation.policy_version,
        sha256=digest(body),
        bytes=len(body),
    )
