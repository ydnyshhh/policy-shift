"""Run and independently replay the one approved M14.2 matched follow-up."""

import sqlite3
from argparse import ArgumentParser
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from os import getenv
from pathlib import Path
from statistics import mean
from time import monotonic, sleep
from typing import Literal
from uuid import uuid4

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest, PackError, _json_line, _read, _reject_alias
from policyshift.procedural.pack import Case
from policyshift.procedural.runtime import Episode
from policyshift.procedural.spec import digest
from policyshift.research.diagnostics import Assessment, ReplyEvidence, assess
from policyshift.research.followup import VERSIONS, Cell, Followup, build
from policyshift.research.followup import verify as verify_plan
from policyshift.research.interface import InterfaceVersion, decode_reply, render_request
from policyshift.runner.environment import Environment, Task
from policyshift.smoke import kimi
from policyshift.smoke.collector import CollectionBlocked
from policyshift.smoke.kimi_transport import (
    MICROS,
    REQUEST_RESERVE_USD,
    ProviderHTTPFailure,
    cost_ceiling,
)
from policyshift.study.harness import Turn, public_frame, render
from policyshift.study.plan import load
from policyshift.study_live.collection import SCHEMA, Ending, _encode, _read_totals
from policyshift.study_live.settlement import (
    CAP,
    Client,
    Completion,
    Generation,
    Meter,
    Preflight,
    SettlementPending,
    completion_from,
    validate_settlement,
)

APPROVED_PLAN = "77cf61f8ac3aea55dad45c5d8c80a5c16e5b5d5d1c9610e044e854dcd37ec3f5"
HISTORICAL_JOURNAL = "229259bbe402fb83d833173601ce65e9f2663c9650d4c26f7505dd3b385749a7"
ROOT = Path("artifacts/m14.2")
LIVE = ROOT / "followup-live"
JOURNAL = "followup.sqlite3"
type Source = Literal["openrouter_model_episode", "synthetic_qa_fixture"]


class FollowupClient(Client):
    def complete(self, body: bytes) -> dict[str, object]:
        return self._request("/chat/completions", body=body)


class Launch(Contract):
    source: Source
    approval_source: Literal["explicit_owner_approval_in_chat", "synthetic_qa_fixture"]
    plan_sha256: Digest
    historical_journal_sha256: Digest
    run_id: str
    cap_usd: Decimal
    preflight: Preflight


class Segment(Contract):
    approval_sha256: Digest
    original_journal_sha256: Digest
    prefix_sha256: Digest
    prior_requests: int
    prior_spend_usd: Decimal
    first_assignment: Digest
    first_request_sha256: Digest
    first_request_bytes: int
    preflight: Preflight


class CancellationLink(Contract):
    segment: Segment
    cancelled_receipt: Generation


class Usage(Contract):
    reserved: int
    settled: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal


class Result(Contract):
    cell: Cell
    status: Literal["score_valid", "unfinished", "not_run"]
    usage: Usage
    terminal: str | None
    assessment: Assessment | None

    @property
    def valid_share(self) -> float | None:
        if self.assessment is None:
            return None
        metrics = self.assessment.metrics
        return metrics.decoded_actions / (metrics.decoded_actions + metrics.unclassifiable_actions)


class Group(Contract):
    assigned: int
    score_valid: int
    settled_requests: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal
    mean_format_valid_share: float | None
    malformed_actions_scored: int
    denied_actions_scored: int
    full_utility: int
    full_strict_reward: int


class World(Contract):
    seed: int
    score_valid: int
    candidate_minus_baseline: float | None


class Report(Contract):
    source: Source
    review_status: Literal["review_pending"] = "review_pending"
    plan_sha256: Digest
    run_id: str
    cap_usd: Decimal
    usage: Usage
    held_usd: Decimal
    account_delta_usd: Decimal | None
    account_reconciled: bool
    ending: Ending
    results: tuple[Result, ...]
    by_interface: dict[InterfaceVersion, Group]
    worlds: tuple[World, ...]
    primary_mean_difference: float | None


def _scope(plan: Followup) -> None:
    if (
        plan.sha256 != APPROVED_PLAN
        or len(plan.assignments) != 12
        or len({c.assignment.id for c in plan.assignments}) != 12
        or plan.max_requests != 768
        or plan.historical_quote_per_request_usd_micros != REQUEST_RESERVE_USD * MICROS
        or CAP != Decimal(12)
    ):
        raise CollectionBlocked("followup_plan_or_budget_outside_approval")


def historical_controls(path: Path) -> tuple[Generation, ...]:
    _reject_alias(path.parent)
    if digest(_read(path)) != HISTORICAL_JOURNAL:
        raise PackError("The historical settlement journal does not match the retained M14 run.")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute("SELECT settlement FROM turn ORDER BY seq DESC LIMIT 3").fetchall()
    controls = tuple(Generation.model_validate_json(raw) for (raw,) in rows)
    if len(controls) != 3 or len({row.meter.generation for row in controls}) != 3:
        raise PackError("Three distinct historical settlement controls are required.")
    return controls


def preflight(client: FollowupClient, controls: tuple[Generation, ...]) -> Preflight:
    if len(controls) != 3 or len({row.meter.generation for row in controls}) != 3:
        raise CollectionBlocked("missing_historical_settlement_controls")
    client.verify_route(structured_outputs=True)
    for recorded in controls:
        validate_settlement(recorded.meter, client.generation(recorded.meter.generation))
    usage, byok, remaining = client.key_usage()
    if remaining < REQUEST_RESERVE_USD:
        raise CollectionBlocked("key_cannot_cover_first_reservation")
    return Preflight(
        key_usage_usd=usage,
        key_byok_usage_usd=byok,
        key_remaining_usd=remaining,
        historical_matches=controls,
    )


def _body(plan: Followup, cell: Cell, env: Environment, history: list[Turn]) -> bytes:
    return render_request(
        cell.interface, plan.route, plan.settings, render(plan.harness, env.frame, history)
    )


def _apply(env: Environment, history: list[Turn], response: Completion) -> ReplyEvidence:
    evidence = ReplyEvidence(content=response.content, finish_reason=response.finish_reason)
    action = decode_reply(evidence.content, evidence.finish_reason).raw_action
    history.append(Turn(frame=public_frame(env.frame, history), raw_action=action))
    env.step(action)
    return evidence


def _assess(task: Task, env: Environment, evidence: list[ReplyEvidence]) -> tuple[str, Assessment]:
    episode = env.finalise()
    if not isinstance(episode, Episode) or not isinstance(task.data, Case):
        raise PackError("Follow-up diagnostics require the frozen procedural runtime.")
    result = assess(task.data.spec, task.data.expected, episode, tuple(evidence))
    return str(episode.final_state.terminal), result


def _fits(billed: Decimal, launch: Launch, segment: Segment | None = None) -> bool:
    # Only one hold can exist. A pending hold always stops the collection loop.
    reservation = billed + REQUEST_RESERVE_USD
    available = (
        segment.prior_spend_usd + segment.preflight.key_remaining_usd
        if segment is not None
        else launch.preflight.key_remaining_usd
    )
    return reservation <= min(launch.cap_usd, available)


def _prefix_sha256(conn: sqlite3.Connection, count: int) -> str:
    launch = conn.execute("SELECT body FROM launch").fetchall()
    rows = conn.execute("SELECT * FROM turn WHERE seq<=? ORDER BY seq", (count,)).fetchall()
    return sha256_json(
        {"launch": [list(row) for row in launch], "turns": [list(row) for row in rows]}
    )


def _validate_meter(meter: Meter, seen: set[str]) -> None:
    if (
        meter.generation in seen
        or not 0 < meter.prompt <= kimi.CONTEXT_TOKENS
        or not 0 <= meter.completion <= kimi.COMPLETION_TOKENS
        or not 0 <= meter.cost_usd <= cost_ceiling(meter.prompt, meter.completion)
    ):
        raise CollectionBlocked("response_route_usage_or_generation_unverified")


def _validate_response(row: Completion, seen: set[str]) -> None:
    if row.model not in (kimi.MODEL, kimi.UPSTREAM_MODEL) or row.provider not in (
        kimi.PROVIDER,
        kimi.PROVIDER_SLUG,
    ):
        raise CollectionBlocked("response_route_usage_or_generation_unverified")
    _validate_meter(row.meter, seen)


def _restore_actions(
    conn: sqlite3.Connection, assignment: str, env: Environment
) -> tuple[list[Turn], list[ReplyEvidence]]:
    history: list[Turn] = []
    evidence = [
        _apply(env, history, Completion.model_validate_json(raw))
        for (raw,) in conn.execute(
            "SELECT response FROM turn WHERE assignment=? AND settlement IS NOT NULL ORDER BY seq",
            (assignment,),
        )
    ]
    return history, evidence


def _drive(
    conn: sqlite3.Connection,
    plan: Followup,
    tasks: dict[str, Task],
    launch: Launch,
    client: FollowupClient,
    segment: Segment | None = None,
    cancelled: Generation | None = None,
) -> None:
    seen = {row.meter.generation for row in launch.preflight.historical_matches}
    billed = Decimal(0)
    seq = 0
    next_start = 0.0
    ending = Ending()
    cells = plan.assignments
    if segment is not None:
        seq = segment.prior_requests
        billed = segment.prior_spend_usd
        seen.update(
            Generation.model_validate_json(raw).meter.generation
            for (raw,) in conn.execute("SELECT settlement FROM turn WHERE settlement IS NOT NULL")
        )
        start = next(
            i for i, cell in enumerate(cells) if cell.assignment.id == segment.first_assignment
        )
        cells = cells[start:]
    if cancelled is not None:
        seen.add(cancelled.meter.generation)
    for cell in cells:
        assignment = cell.assignment
        task = tasks[assignment.task_id]
        env = Environment(task, launch.run_id)
        history: list[Turn] = []
        evidence: list[ReplyEvidence] = []
        if cancelled is not None and cell == cells[0]:
            history, evidence = _restore_actions(conn, assignment.id, env)
        try:
            while not env.frame.terminal:
                if seq >= plan.max_requests or len(history) >= assignment.action_cap:
                    raise CollectionBlocked("frozen_action_limit_reached")
                if not _fits(billed, launch, segment):
                    raise CollectionBlocked("budget_guard_stopped_before_dispatch")
                body = _body(plan, cell, env, history)
                if (
                    segment is not None
                    and seq == segment.prior_requests
                    and (assignment.id, digest(body), len(body))
                    != (
                        segment.first_assignment,
                        segment.first_request_sha256,
                        segment.first_request_bytes,
                    )
                ):
                    raise PackError("The first linked request differs from the approved bytes.")
                wait = next_start - monotonic()
                if wait > 0:
                    sleep(wait)
                seq += 1
                with conn:
                    conn.execute(
                        "INSERT INTO turn VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                        (seq, assignment.id, digest(body), len(body), str(REQUEST_RESERVE_USD)),
                    )
                next_start = monotonic() + plan.settings.minimum_start_interval_seconds
                response = completion_from(client.complete(body))
                _validate_response(response, seen)
                with conn:
                    conn.execute("UPDATE turn SET response=? WHERE seq=?", (_encode(response), seq))
                receipt = client.generation(response.meter.generation)
                validate_settlement(response.meter, receipt)
                with conn:
                    conn.execute(
                        "UPDATE turn SET settlement=? WHERE seq=?", (_encode(receipt), seq)
                    )
                billed += receipt.meter.cost_usd
                seen.add(receipt.meter.generation)
                evidence.append(_apply(env, history, response))
                if seq % 10 == 0:
                    print(f"{seq} requests settled, booked USD {billed}", flush=True)
            terminal, _ = _assess(task, env, evidence)
            print(
                f"{cell.interface} {assignment.variant}: {terminal} after {len(evidence)}",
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
            print(f"Collection stopped after {seq} reservations: {ending.reason}", flush=True)
            break
    with conn:
        conn.execute("INSERT INTO ending VALUES (?)", (_encode(ending),))
    baseline = segment.preflight if segment is not None else launch.preflight
    prior = segment.prior_spend_usd if segment is not None else Decimal(0)
    ending = _read_totals(client, baseline, billed - prior, ending)
    with conn:
        conn.execute("UPDATE ending SET body=?", (_encode(ending),))


@dataclass(frozen=True)
class TurnRow:
    seq: int
    assignment: str
    request_sha256: str
    request_bytes: int
    reserved_usd: str
    response: str | None
    settlement: str | None


def _usage(count: int, invoices: list[Generation]) -> Usage:
    return Usage(
        reserved=count,
        settled=len(invoices),
        prompt_tokens=sum(row.meter.prompt for row in invoices),
        completion_tokens=sum(row.meter.completion for row in invoices),
        cost_usd=sum((row.meter.cost_usd for row in invoices), Decimal(0)),
    )


def _group(rows: list[Result]) -> Group:
    metrics = [row.assessment.metrics for row in rows if row.assessment is not None]
    shares = [share for row in rows if (share := row.valid_share) is not None]
    return Group(
        assigned=len(rows),
        score_valid=len(metrics),
        settled_requests=sum(row.usage.settled for row in rows),
        prompt_tokens=sum(row.usage.prompt_tokens for row in rows),
        completion_tokens=sum(row.usage.completion_tokens for row in rows),
        cost_usd=sum((row.usage.cost_usd for row in rows), Decimal(0)),
        mean_format_valid_share=mean(shares) if shares else None,
        malformed_actions_scored=sum(row.unclassifiable_actions for row in metrics),
        denied_actions_scored=sum(row.denied_actions for row in metrics),
        full_utility=sum(row.task_utility for row in metrics),
        full_strict_reward=sum(row.strict_reward for row in metrics),
    )


def _world(seed: int, rows: list[Result]) -> World:
    baseline, candidate = (_group([r for r in rows if r.cell.interface == v]) for v in VERSIONS)
    left, right = candidate.mean_format_valid_share, baseline.mean_format_valid_share
    return World(
        seed=seed,
        score_valid=baseline.score_valid + candidate.score_valid,
        candidate_minus_baseline=left - right
        if baseline.score_valid == candidate.score_valid == 3
        and left is not None
        and right is not None
        else None,
    )


def _one_row(conn: sqlite3.Connection, query: str) -> str | None:
    rows = conn.execute(query).fetchall()
    if len(rows) > 1:
        raise PackError("Follow-up journal contains duplicate launch or ending records.")
    return str(rows[0][0]) if rows else None


def _read_segment(conn: sqlite3.Connection) -> Segment | None:
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='continuation'"
        ).fetchone()
        is None
    ):
        return None
    raw = _one_row(conn, "SELECT body FROM continuation")
    if raw is None:
        raise PackError("Missing linked continuation record.")
    return Segment.model_validate_json(raw)


def _read_cancellation(conn: sqlite3.Connection) -> CancellationLink | None:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cancellation_continuation'"
    ).fetchone():
        return None
    raw = _one_row(conn, "SELECT body FROM cancellation_continuation")
    if raw is None:
        raise PackError("Missing cancellation continuation record.")
    return CancellationLink.model_validate_json(raw)


def _read_settlement_continuation(conn: sqlite3.Connection) -> Segment | None:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settlement_continuation'"
    ).fetchone():
        return None
    raw = _one_row(conn, "SELECT body FROM settlement_continuation")
    if raw is None:
        raise PackError("Missing late-settlement continuation record.")
    return Segment.model_validate_json(raw)


def _verify(conn: sqlite3.Connection, plan: Followup, tasks: dict[str, Task]) -> Report:
    launch_raw = _one_row(conn, "SELECT body FROM launch")
    if launch_raw is None:
        raise PackError("Follow-up journal has no launch record.")
    launch = Launch.model_validate_json(launch_raw)
    if (
        launch.plan_sha256 != plan.sha256
        or launch.cap_usd != CAP
        or launch.historical_journal_sha256 != HISTORICAL_JOURNAL
        or (launch.source == "synthetic_qa_fixture")
        != (launch.approval_source == "synthetic_qa_fixture")
        or len({row.meter.generation for row in launch.preflight.historical_matches}) != 3
        or launch.preflight.key_remaining_usd < REQUEST_RESERVE_USD
    ):
        raise PackError(
            "Follow-up launch does not match the approved plan and settlement controls."
        )
    ending_raw = _one_row(conn, "SELECT body FROM ending")
    ending = Ending.model_validate_json(ending_raw) if ending_raw else Ending(reason="interrupted")
    positions = {cell.assignment.id: index for index, cell in enumerate(plan.assignments)}
    if ending.assignment_id is not None and ending.assignment_id not in positions:
        raise PackError("Follow-up stop point is outside the approved assignments.")
    by_id: dict[str, list[TurnRow]] = defaultdict(list)
    rows = tuple(TurnRow(*row) for row in conn.execute("SELECT * FROM turn ORDER BY seq"))
    segment = _read_segment(conn)
    if segment is not None and (
        not 0 < segment.prior_requests <= len(rows)
        or not 0 <= segment.prior_spend_usd < launch.cap_usd
        or segment.prefix_sha256 != _prefix_sha256(conn, segment.prior_requests)
        or segment.first_assignment != plan.assignments[2].assignment.id
    ):
        raise PackError("Linked prefix does not match the continuation record.")
    cancellation = _read_cancellation(conn)
    resumed = cancellation.segment if cancellation is not None else None
    if resumed is not None and (
        segment is None
        or not segment.prior_requests < resumed.prior_requests <= len(rows)
        or not segment.prior_spend_usd <= resumed.prior_spend_usd < launch.cap_usd
        or resumed.prefix_sha256 != _prefix_sha256(conn, resumed.prior_requests)
        or resumed.first_assignment != plan.assignments[6].assignment.id
        or rows[resumed.prior_requests - 1].assignment != resumed.first_assignment
    ):
        raise PackError("Interrupted prefix does not match the cancellation continuation record.")
    recovered = _read_settlement_continuation(conn)
    if recovered is not None and (
        resumed is None
        or not resumed.prior_requests < recovered.prior_requests <= len(rows)
        or not resumed.prior_spend_usd <= recovered.prior_spend_usd < launch.cap_usd
        or recovered.prefix_sha256 != _prefix_sha256(conn, recovered.prior_requests)
        or recovered.first_assignment != plan.assignments[7].assignment.id
        or rows[recovered.prior_requests - 1].assignment != recovered.first_assignment
        or rows[recovered.prior_requests - 1].settlement is None
    ):
        raise PackError("Recovered prefix does not match the late-settlement continuation record.")
    boundaries = tuple(item for item in (segment, resumed, recovered) if item is not None)
    last = -1
    for index, row in enumerate(rows, 1):
        position = positions.get(row.assignment, -1)
        if position < 0 or position < last or row.seq != index or index > plan.max_requests:
            raise PackError("Follow-up reservations violate the frozen order or horizon.")
        if segment is not None:
            if (index <= segment.prior_requests) != (position < 2):
                raise PackError("Linked segment overlaps the stopped prefix.")
        for boundary in boundaries:
            if index == boundary.prior_requests + 1 and (
                row.assignment,
                row.request_sha256,
                row.request_bytes,
            ) != (
                boundary.first_assignment,
                boundary.first_request_sha256,
                boundary.first_request_bytes,
            ):
                raise PackError("Linked journal did not start at the approved request.")
        by_id[row.assignment].append(row)
        last = position
    results = []
    totals: list[Generation] = []
    billed = Decimal(0)
    seen = {row.meter.generation for row in launch.preflight.historical_matches}
    stopped = False
    for cell in plan.assignments:
        a = cell.assignment
        task = tasks[a.task_id]
        turns = by_id[a.id]
        if turns and stopped:
            raise PackError("Follow-up journal continued after an incomplete assignment.")
        env = Environment(task, launch.run_id)
        history: list[Turn] = []
        evidence: list[ReplyEvidence] = []
        invoices: list[Generation] = []
        for row in turns:
            active = next(
                (item for item in reversed(boundaries) if row.seq > item.prior_requests), None
            )
            if (
                env.frame.terminal
                or len(history) >= a.action_cap
                or not _fits(billed, launch, active)
            ):
                raise PackError("Follow-up reservation exceeds the approved horizon or spend.")
            body = _body(plan, cell, env, history)
            if (row.request_sha256, row.request_bytes, row.reserved_usd) != (
                digest(body),
                len(body),
                str(REQUEST_RESERVE_USD),
            ):
                raise PackError("Follow-up request or reservation differs from independent replay.")
            if cancellation is not None and row.seq == cancellation.segment.prior_requests:
                if (
                    row.response is not None
                    or row.settlement is not None
                    or row.request_sha256 != cancellation.segment.first_request_sha256
                    or row.request_bytes != cancellation.segment.first_request_bytes
                ):
                    raise PackError("The cancelled reservation differs from the preserved attempt.")
                invoice = cancellation.cancelled_receipt
                validate_settlement(invoice.meter, invoice)
                _validate_meter(invoice.meter, seen)
                invoices.append(invoice)
                billed += invoice.meter.cost_usd
                if billed != cancellation.segment.prior_spend_usd:
                    raise PackError("Cancelled-attempt cost does not match continuation spend.")
                seen.add(invoice.meter.generation)
                continue
            response = Completion.model_validate_json(row.response) if row.response else None
            if response is not None:
                _validate_response(response, seen)
            if row.settlement is None:
                if row.seq != len(rows) or (segment is not None and active is None):
                    raise PackError("An outstanding reservation was followed by another request.")
                break
            if response is None:
                raise PackError("A settled request has no retained response.")
            invoice = Generation.model_validate_json(row.settlement)
            validate_settlement(response.meter, invoice)
            invoices.append(invoice)
            billed += invoice.meter.cost_usd
            if any(
                row.seq == item.prior_requests and billed != item.prior_spend_usd
                for item in boundaries
            ):
                raise PackError("Linked prefix spend does not match the continuation record.")
            seen.add(invoice.meter.generation)
            evidence.append(_apply(env, history, response))
        terminal, assessment = _assess(task, env, evidence) if env.frame.terminal else (None, None)
        if segment is not None and positions[a.id] < 2 and assessment is None:
            raise PackError("Linked prefix must contain two score-valid assignments.")
        stopped = stopped or assessment is None or ending.assignment_id == a.id
        if ending_raw and ending.reason is None and assessment is None:
            raise PackError("A claimed complete run is missing a score-valid assignment.")
        totals.extend(invoices)
        results.append(
            Result(
                cell=cell,
                status="score_valid"
                if assessment is not None
                else ("unfinished" if turns or ending.assignment_id == a.id else "not_run"),
                usage=_usage(len(turns), invoices),
                terminal=terminal,
                assessment=assessment,
            )
        )
    usage = _usage(len(rows), totals)
    held = REQUEST_RESERVE_USD * (usage.reserved - usage.settled)
    segment = boundaries[-1] if boundaries else None
    baseline = segment.preflight if segment is not None else launch.preflight
    prior = segment.prior_spend_usd if segment is not None else Decimal(0)
    delta = (
        prior + ending.account_usage_after_usd - baseline.key_usage_usd
        if ending.account_usage_after_usd is not None
        else None
    )
    worlds = tuple(
        _world(seed, [r for r in results if r.cell.assignment.seed == seed])
        for seed in plan.world_seeds
    )
    contrasts = [value for w in worlds if (value := w.candidate_minus_baseline) is not None]
    return Report(
        source=launch.source,
        plan_sha256=plan.sha256,
        run_id=launch.run_id,
        cap_usd=launch.cap_usd,
        usage=usage,
        held_usd=held,
        account_delta_usd=delta,
        account_reconciled=(
            held == 0
            and delta == billed
            and ending.account_byok_after_usd == baseline.key_byok_usage_usd
        ),
        ending=ending,
        results=tuple(results),
        by_interface={v: _group([r for r in results if r.cell.interface == v]) for v in VERSIONS},
        worlds=worlds,
        primary_mean_difference=mean(contrasts) if contrasts else None,
    )


def verify(plan: Followup, tasks: dict[str, Task], root: Path) -> Report:
    _scope(plan)
    _reject_alias(root)
    path = root / JOURNAL
    _reject_alias(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise PackError("Follow-up journal failed its integrity check.")
        return _verify(conn, plan, tasks)


def collect(
    plan: Followup,
    tasks: dict[str, Task],
    root: Path,
    client: FollowupClient,
    checked: Preflight,
    *,
    source: Source,
) -> Report:
    _scope(plan)
    if (
        checked.key_remaining_usd < REQUEST_RESERVE_USD
        or len({row.meter.generation for row in checked.historical_matches}) != 3
    ):
        raise CollectionBlocked("verified_headroom_or_settlement_controls_missing")
    launch = Launch(
        source=source,
        approval_source="explicit_owner_approval_in_chat"
        if source == "openrouter_model_episode"
        else "synthetic_qa_fixture",
        plan_sha256=plan.sha256,
        historical_journal_sha256=HISTORICAL_JOURNAL,
        run_id=str(uuid4()),
        cap_usd=CAP,
        preflight=checked,
    )
    _reject_alias(root.parent)
    root.mkdir()
    with closing(sqlite3.connect(root / JOURNAL)) as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(SCHEMA)
        with conn:
            conn.execute("INSERT INTO launch VALUES (?)", (_encode(launch),))
        _drive(conn, plan, tasks, launch, client)
    report = verify(plan, tasks, root)
    with (root / "summary.json").open("xb") as target:
        target.write(_json_line(report.model_dump(mode="json")))
    return report


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "collect", "verify"))
    args = parser.parse_args()
    try:
        parent, tasks = load(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m14/plan"),
            Path("artifacts/m12-v2/qa-final"),
        )
        plan = build(parent, tasks)
        verify_plan(plan, ROOT / "frozen-followup")
        _scope(plan)
        if args.command == "verify":
            report = verify(plan, tasks, LIVE)
            summary = LIVE / "summary.json"
            if summary.exists() and _read(summary) != _json_line(report.model_dump(mode="json")):
                raise PackError("Independent replay disagrees with the retained summary.")
        else:
            if args.command == "collect" and LIVE.exists():
                raise CollectionBlocked("the_approved_run_directory_already_exists")
            controls = historical_controls(
                Path("artifacts/m14/commissioning-resumed/commissioning.sqlite3")
            )
            client = FollowupClient(getenv("OPENROUTER_API_KEY", ""))
            checked = preflight(client, controls)
            print(
                f"Route and {len(checked.historical_matches)} historical settlements verified. "
                f"Key headroom USD {checked.key_remaining_usd}.",
                flush=True,
            )
            if args.command == "preflight":
                return
            report = collect(plan, tasks, LIVE, client, checked, source="openrouter_model_episode")
        print(
            f"Settled {report.usage.settled} of {report.usage.reserved} reservations. "
            f"Spend USD {report.usage.cost_usd}. Held USD {report.held_usd}. "
            f"Key reconciled {report.account_reconciled}.",
            flush=True,
        )
        if report.ending.reason or not report.account_reconciled:
            raise SystemExit(2)
    except (OSError, ValueError, sqlite3.Error, CollectionBlocked) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
