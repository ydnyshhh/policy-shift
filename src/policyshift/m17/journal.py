"""Synthetic-only durable reservations and independent request replay."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from policyshift.core import Contract, sha256_json
from policyshift.dataset import Digest, PackError, _read, _reject_alias
from policyshift.m17.plan import Assignment, Phase, Plan, encode
from policyshift.procedural.oracle import Score, evaluate
from policyshift.procedural.pack import Case
from policyshift.procedural.runtime import Session, Step
from policyshift.procedural.spec import digest
from policyshift.research.diagnostics import ActionFinding, ReplyEvidence, _findings, assess
from policyshift.research.interface import decode_reply, render_request
from policyshift.runner.interface import Frame
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study.harness import Input, Turn, public_frame, render, synthetic_reply
from policyshift.study_live.settlement import Completion, Generation, Meter, validate_settlement

type Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
type FixtureFault = Literal[
    "none",
    "timeout",
    "pending",
    "duplicate",
    "mismatch",
    "route",
    "category",
    "key_drift",
    "after_reserve",
    "after_reply",
    "cancelled",
    "counter_disagreement",
    "billed_category",
]
type EndReason = Literal[
    "complete",
    "preflight_blocked",
    "budget_guard",
    "provider_timeout",
    "settlement_unavailable",
    "invalid_receipt",
    "cancelled",
    "ledger_discrepancy",
    "interrupted",
    "input_limit",
]
type Status = Literal[
    "not_run",
    "score_valid",
    "score_invalid",
    "provider_failed",
    "budget_interrupted",
    "admission_blocked",
    "infrastructure_interrupted",
]
JOURNAL = "journal.sqlite3"
GEN_PREFIX = "gen-m17-fixture-"
FIXTURE_COST = Decimal("0.000100")
PRICE_CATEGORIES = ("completion", "input_cache_read", "prompt")


class Offer(Contract):
    route_sha256: Digest
    categories: tuple[str, ...] = PRICE_CATEGORIES
    key_usage_usd: Money
    key_headroom_usd: Money


class Receipt(Contract):
    generation: Generation
    cancelled: bool = False


class Lookup(Contract):
    outcome: Literal["pending", "receipt", "unknown_category"]
    receipt: Receipt | None = None


class Entry(Contract):
    physical: int
    assignment_id: Digest
    logical: int
    request_id: Digest
    request_sha256: Digest
    request_bytes: int
    reserve_usd: Money
    dispatched: bool = False
    response: Completion | None = None
    synthetic_latency_us: int | None = None
    lookups: tuple[Lookup, ...] = ()
    settlement: Receipt | None = None
    step_sha256: Digest | None = None
    policy_version: int | None = None
    result_code: str | None = None


class Launch(Contract):
    schema_version: Literal["m17-journal-1"] = "m17-journal-1"
    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    paid_calls: Literal[0] = 0
    run_id: Digest
    plan_sha256: Digest
    count: int
    simulated_cap_usd: Money
    simulated_fee_reserve_usd: Money
    before: Offer
    repeated: Offer


class End(Contract):
    reason: EndReason
    assignment_id: Digest | None
    ending_key_usage_usd: Money | None = None


class Link(Contract):
    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    previous_journal_sha256: Digest
    previous_report_sha256: Digest
    resume_plan_sha256: Digest
    previous_requests: int
    recovered_request: int | None
    next_request_sha256: Digest | None
    previous_simulated_spend_usd: Money
    before: Offer
    repeated: Offer


class Trace(Contract):
    assignment: Assignment
    status: Status
    terminal: str | None
    score: Score | None
    steps: tuple[Step, ...]
    findings: tuple[ActionFinding, ...]
    entries: tuple[Entry, ...]


class Report(Contract):
    schema_version: Literal["m17-replay-1"] = "m17-replay-1"
    source: Literal["synthetic_qa_fixture"] = "synthetic_qa_fixture"
    review_status: Literal["review_pending"] = "review_pending"
    paid_calls: Literal[0] = 0
    paid_spend_usd: Literal[0] = 0
    plan_sha256: Digest
    journal_sha256: Digest
    ending: End
    settled_usd: Money
    held_usd: Money
    simulated_account_reconciled: bool
    trace: tuple[Trace, ...]


@dataclass
class Driver:
    case: Case
    session: Session
    frame: Frame
    history: list[Turn] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    evidence: list[ReplyEvidence] = field(default_factory=list)

    @classmethod
    def start(cls, case: Case, run_id: str, assignment_id: str) -> "Driver":
        session = Session(case.spec, source="qa_fixture", run_id=run_id, episode_id=assignment_id)
        return cls(case, session, Frame(observation=session.initial))

    def request(self, plan: Plan) -> bytes:
        return render_request(
            plan.interface,
            plan.route,
            plan.settings,
            render(plan.harness, self.frame, self.history),
        )

    def apply(self, completion: Completion) -> Step:
        reply = decode_reply(completion.content, completion.finish_reason)
        self.history.append(
            Turn(frame=public_frame(self.frame, self.history), raw_action=reply.raw_action)
        )
        step = self.session.step(reply.raw_action)
        self.steps.append(step)
        self.evidence.append(
            ReplyEvidence(content=completion.content, finish_reason=completion.finish_reason)
        )
        self.frame = Frame(observation=step.observation, result=step.result)
        return step

    def findings(self, *, scored: bool) -> tuple[ActionFinding, ...]:
        if scored:
            return assess(
                self.case.spec, self.case.expected, self.session.finalise(), tuple(self.evidence)
            ).actions
        return tuple(
            _findings(step, self.case.expected, evidence)
            for step, evidence in zip(self.steps, self.evidence, strict=True)
        )


type Policy = Callable[[Entry, Input], str | None]


class Fixture:
    """The qualification transport has no network, credential or client dependency."""

    def __init__(
        self,
        plan: Plan,
        *,
        fault: FixtureFault = "none",
        at: int = 1,
        headroom: Decimal = Decimal(18),
        policy: Policy | None = None,
    ) -> None:
        self.plan = plan
        self.fault = fault
        self.at = at
        self.headroom = headroom
        self.policy = policy
        self.simulated_usage = Decimal(0)
        self.inspections = 0
        self.dispatches: list[int] = []

    def inspect(self) -> Offer:
        self.inspections += 1
        return Offer(
            route_sha256="0" * 64
            if self.fault == "route"
            else self.plan.historical_route_snapshot_sha256,
            categories=(*PRICE_CATEGORIES, "unknown")
            if self.fault == "category"
            else PRICE_CATEGORIES,
            key_usage_usd=self.simulated_usage
            + (FIXTURE_COST if self.fault == "key_drift" and self.inspections > 1 else 0),
            key_headroom_usd=self.headroom,
        )

    def complete(self, item: Entry, raw: bytes) -> Completion | None:
        self.dispatches.append(item.physical)
        if item.physical == self.at and self.fault in ("timeout", "cancelled"):
            return None
        payload = Input.model_validate_json(json.loads(raw)["messages"][1]["content"])
        text = self.policy(item, payload) if self.policy else synthetic_reply(payload)
        return Completion(
            model=self.plan.route.model,
            provider="Wafer",
            meter=Meter(
                generation=f"{GEN_PREFIX}{item.physical}",
                prompt=1000,
                completion=10,
                cost_usd=FIXTURE_COST,
            ),
            reasoning=0,
            cached=0,
            finish_reason="stop",
            content=text,
        )

    def lookup(self, item: Entry) -> tuple[Lookup, ...]:
        if item.physical == self.at and self.fault == "pending":
            return (Lookup(outcome="pending"),) * 8
        if item.physical == self.at and self.fault == "billed_category":
            return (Lookup(outcome="unknown_category"),)
        receipt = mock_receipt(self.plan, item.physical, cancelled=item.response is None)
        if item.physical == self.at and self.fault in ("mismatch", "duplicate"):
            meter = receipt.generation.meter.model_copy(
                update={
                    "prompt": 500 if self.fault == "mismatch" else 1000,
                    "generation": f"{GEN_PREFIX}{item.physical - 1}"
                    if self.fault == "duplicate"
                    else receipt.generation.meter.generation,
                }
            )
            receipt = Receipt(generation=receipt.generation.model_copy(update={"meter": meter}))
        return (Lookup(outcome="receipt", receipt=receipt),)


def mock_receipt(plan: Plan, physical: int, *, cancelled: bool = False) -> Receipt:
    return Receipt(
        cancelled=cancelled,
        generation=Generation(
            meter=Meter(
                generation=f"{GEN_PREFIX}{physical}",
                prompt=1000,
                completion=10,
                cost_usd=FIXTURE_COST,
            ),
            model=plan.route.upstream_model,
            provider="Wafer",
            is_byok=False,
        ),
    )


def _quote(
    plan: Plan, launch: Launch, offer: Offer, phase: Phase, total: Decimal, segment_total: Decimal
) -> bool:
    reserve = plan.historical_request_reserve_usd
    return (
        total + reserve <= min(launch.simulated_cap_usd, plan.proposed_phase_caps_usd[phase])
        and segment_total + reserve <= offer.key_headroom_usd
    )


def _compatible(plan: Plan, first: Offer, second: Offer) -> bool:
    return (
        first == second
        and first.route_sha256 == plan.historical_route_snapshot_sha256
        and first.categories == PRICE_CATEGORIES
    )


def _response(plan: Plan, entry: Entry, value: Completion) -> bool:
    return (
        value.model in (plan.route.model, plan.route.upstream_model)
        and value.provider == "Wafer"
        and value.meter.generation == f"{GEN_PREFIX}{entry.physical}"
        and 0 <= (value.reasoning or 0) <= value.meter.completion
        and 0 <= (value.cached or 0) <= value.meter.prompt
        and (value.content is None or len(value.content.encode()) <= plan.settings.max_body_bytes)
    )


def _receipt(plan: Plan, entry: Entry, value: Receipt, seen: set[str]) -> None:
    invoice = value.generation
    meter = invoice.meter
    rates = plan.route.pricing_usd_per_token
    if (
        invoice.model != plan.route.upstream_model
        or invoice.provider != "Wafer"
        or invoice.is_byok
        or meter.generation in seen
        or meter.generation != f"{GEN_PREFIX}{entry.physical}"
        or not 0 <= meter.prompt <= plan.route.context_tokens
        or not 0 <= meter.completion <= plan.settings.max_completion_tokens
        or not meter.cost_usd.is_finite()
        or not 0
        <= meter.cost_usd
        <= min(
            entry.reserve_usd,
            meter.prompt * Decimal(rates["prompt"])
            + meter.completion * Decimal(rates["completion"]),
        )
        or (entry.response is None) != value.cancelled
        or not entry.dispatched
    ):
        raise PackError("Invalid or duplicate synthetic generation receipt.")
    if entry.response is not None:
        if not _response(plan, entry, entry.response):
            raise PackError("The retained reply has the wrong provider or request identity.")
        validate_settlement(entry.response.meter, invoice)


def _check_lookups(entry: Entry) -> None:
    if len(entry.lookups) > 9 or any(
        (lookup.outcome == "receipt") != (lookup.receipt is not None) for lookup in entry.lookups
    ):
        raise PackError("Invalid settlement lookup evidence.")
    if any(lookup.outcome == "unknown_category" for lookup in entry.lookups[:-1]):
        raise PackError("Lookups continued after an unknown billing category.")
    if entry.settlement is not None:
        if not entry.lookups or entry.lookups[-1].receipt != entry.settlement:
            raise PackError("A settlement requires its preserved lookup receipt.")
    if entry.response is not None and not entry.dispatched:
        raise PackError("A reply has no prior dispatch record.")


@contextmanager
def _db(root: Path, *, readonly: bool = False, fresh: bool = False) -> Iterator[sqlite3.Connection]:
    if fresh:
        _reject_alias(root.parent)
        root.mkdir()
    _reject_alias(root)
    path = root / JOURNAL
    _reject_alias(path)
    mode = "ro" if readonly else "rwc" if fresh else "rw"
    with closing(sqlite3.connect(path.resolve().as_uri() + f"?mode={mode}", uri=True)) as db:
        if readonly:
            db.execute("BEGIN")
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise PackError("The M17 run failed the SQLite integrity check.")
        else:
            db.execute("PRAGMA synchronous=FULL")
        if fresh:
            db.executescript("""
                CREATE TABLE metadata (kind TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE turn (physical INTEGER PRIMARY KEY, body TEXT NOT NULL);
            """)
        yield db


def _meta(db: sqlite3.Connection, item: Contract, kind: str) -> None:
    with db:
        db.execute("INSERT INTO metadata VALUES (?,?)", (kind, encode(item)))


def _save(db: sqlite3.Connection, item: Entry, *, reserve: bool = False) -> None:
    with db:
        if reserve:
            db.execute("INSERT INTO turn VALUES (?,?)", (item.physical, encode(item)))
        elif (
            db.execute(
                "UPDATE turn SET body=? WHERE physical=?", (encode(item), item.physical)
            ).rowcount
            != 1
        ):
            raise PackError("No valid physical reservation is available for this update.")


def _new_entry(
    plan: Plan, run: Launch, row: Assignment, driver: Driver, physical: int, body: bytes
) -> Entry:
    return Entry(
        physical=physical,
        assignment_id=row.assignment_id,
        logical=len(driver.steps) + 1,
        request_id=sha256_json([run.run_id, physical]),
        request_sha256=digest(body),
        request_bytes=len(body),
        reserve_usd=plan.historical_request_reserve_usd,
    )


def _with_receipt(driver: Driver, item: Entry, receipt: Receipt) -> Entry:
    if item.response is None:
        return item.model_copy(update={"settlement": receipt})
    step = driver.apply(item.response)
    return item.model_copy(
        update={
            "settlement": receipt,
            "step_sha256": digest(encode(step)),
            "policy_version": step.policy_version,
            "result_code": step.result.code,
        }
    )


def _dispatch(
    db: sqlite3.Connection,
    plan: Plan,
    client: Fixture,
    driver: Driver,
    item: Entry,
    body: bytes,
    seen: set[str],
) -> tuple[Entry, EndReason | None]:
    _save(db, item, reserve=True)
    if client.fault == "after_reserve" and client.at == item.physical:
        return item, "interrupted"
    item = item.model_copy(update={"dispatched": True})
    _save(db, item)
    response = client.complete(item, body)
    if response is None and not (client.fault == "cancelled" and client.at == item.physical):
        return item, "provider_timeout"
    if response is not None:
        item = item.model_copy(
            update={"response": response, "synthetic_latency_us": 40_000 + item.physical}
        )
        _save(db, item)
    if client.fault == "after_reply" and client.at == item.physical:
        return item, "interrupted"
    for lookup in client.lookup(item):
        item = item.model_copy(update={"lookups": (*item.lookups, lookup)})
        _save(db, item)
    receipt = item.lookups[-1].receipt
    if receipt is None:
        return item, "invalid_receipt" if item.lookups[
            -1
        ].outcome == "unknown_category" else "settlement_unavailable"
    try:
        _receipt(plan, item, receipt, seen)
    except (PackError, CollectionBlocked):
        return item, "invalid_receipt"
    item = _with_receipt(driver, item, receipt)
    _save(db, item)
    seen.add(receipt.generation.meter.generation)
    client.simulated_usage += receipt.generation.meter.cost_usd
    return item, "cancelled" if receipt.cancelled else None


def _drive(
    db: sqlite3.Connection,
    plan: Plan,
    cases: dict[str, Case],
    launch: Launch,
    client: Fixture,
    offer: Offer,
    *,
    index: int = 0,
    driver: Driver | None = None,
    physical: int = 0,
    settled: Decimal = Decimal(0),
    seen: set[str] | None = None,
) -> End:
    seen = set() if seen is None else seen
    boundary = settled
    for row in plan.ordered[index : launch.count]:
        current = driver or Driver.start(cases[row.task_id], launch.run_id, row.assignment_id)
        driver = None
        while not current.frame.terminal:
            if not _quote(plan, launch, offer, row.phase, settled, settled - boundary):
                return End(reason="budget_guard", assignment_id=row.assignment_id)
            try:
                body = current.request(plan)
            except ValueError:
                return End(reason="input_limit", assignment_id=row.assignment_id)
            physical += 1
            item, reason = _dispatch(
                db,
                plan,
                client,
                current,
                _new_entry(plan, launch, row, current, physical, body),
                body,
                seen,
            )
            if item.settlement:
                settled += item.settlement.generation.meter.cost_usd
            if reason:
                return End(reason=reason, assignment_id=row.assignment_id)
    usage = client.simulated_usage + (FIXTURE_COST if client.fault == "counter_disagreement" else 0)
    return End(
        reason="complete"
        if usage - offer.key_usage_usd == settled - boundary
        else "ledger_discrepancy",
        assignment_id=None,
        ending_key_usage_usd=usage,
    )


def collect(
    plan: Plan,
    cases: dict[str, Case],
    root: Path,
    client: Fixture,
    *,
    count: int = 120,
    cap: Decimal = Decimal(18),
) -> None:
    if type(client) is not Fixture or client.plan != plan or not 1 <= count <= len(plan.ordered):
        raise PackError("M17.0 accepts only built-in synthetic fixtures for the exact plan.")
    before, repeated = client.inspect(), client.inspect()
    launch = Launch(
        plan_sha256=plan.sha256,
        run_id=sha256_json([plan.sha256, count, "synthetic_qa_fixture"]),
        count=count,
        simulated_cap_usd=cap,
        simulated_fee_reserve_usd=plan.minimum_fee_reserve_usd,
        before=before,
        repeated=repeated,
    )
    _validate_launch(plan, launch)
    with _db(root, fresh=True) as db:
        _meta(db, launch, "launch")
        if not _compatible(plan, before, repeated):
            ending = End(reason="preflight_blocked", assignment_id=plan.ordered[0].assignment_id)
        else:
            ending = _drive(db, plan, cases, launch, client, before)
        if ending.reason != "interrupted":
            _meta(db, ending, "end")


def _validate_launch(plan: Plan, launch: Launch) -> None:
    if (
        launch.plan_sha256 != plan.sha256
        or not 1 <= launch.count <= len(plan.ordered)
        or launch.run_id != sha256_json([plan.sha256, launch.count, "synthetic_qa_fixture"])
        or launch.simulated_fee_reserve_usd < plan.minimum_fee_reserve_usd
        or launch.simulated_cap_usd + launch.simulated_fee_reserve_usd > plan.cap_including_fees_usd
    ):
        raise PackError("The run is outside its frozen plan or simulated cap.")


@dataclass
class Replay:
    report: Report
    launch: Launch
    entries: tuple[Entry, ...]
    position: int
    driver: Driver | None
    seen: set[str]
    link: Link | None


def _read_run(plan: Plan, cases: dict[str, Case], root: Path, parents: tuple[Path, ...]) -> Replay:
    _reject_alias(root)
    original = digest(_read(root / JOURNAL))
    with _db(root, readonly=True) as db:
        meta = dict(db.execute("SELECT kind, body FROM metadata"))
        if not {"launch"} <= meta.keys() <= {"launch", "end", "link"}:
            raise PackError("Unexpected M17 journal metadata.")
        launch = Launch.model_validate_json(meta["launch"])
        link = Link.model_validate_json(meta["link"]) if "link" in meta else None
        pairs = db.execute("SELECT physical,body FROM turn ORDER BY physical").fetchall()
        entries = tuple(Entry.model_validate_json(raw) for _, raw in pairs)
        ending = End.model_validate_json(meta["end"]) if "end" in meta else None
        if (
            any(
                seq != i or item.physical != i or encode(item) != raw
                for i, ((seq, raw), item) in enumerate(zip(pairs, entries, strict=True), 1)
            )
            or encode(launch) != meta["launch"]
            or (link is not None and encode(link) != meta["link"])
            or (ending is not None and encode(ending) != meta["end"])
        ):
            raise PackError("Noncanonical records in the M17 journal.")
    if digest(_read(root / JOURNAL)) != original:
        raise PackError("M17 journal changed during read-only verification.")
    _validate_launch(plan, launch)
    prior = _read_run(plan, cases, parents[-1], parents[:-1]) if parents else None
    if (link is None) != (prior is None):
        raise PackError("Linked replay requires the exact prior journal chain.")
    if link is not None and prior is not None:
        _verify_link(plan, launch, entries, link, prior)
    return _replay(plan, cases, launch, link, prior, entries, ending, original)


def _verify_link(
    plan: Plan, launch: Launch, entries: tuple[Entry, ...], link: Link, prior: Replay
) -> None:
    old = prior.entries
    if (
        launch != prior.launch
        or link.resume_plan_sha256 != plan.sha256
        or link.previous_journal_sha256 != prior.report.journal_sha256
        or link.previous_report_sha256 != digest(encode(prior.report))
        or link.previous_requests != len(old)
        or len(entries) < len(old)
        or link.previous_simulated_spend_usd != prior.report.settled_usd
        or prior.report.ending.reason
        in ("preflight_blocked", "ledger_discrepancy", "invalid_receipt")
        or not _compatible(plan, link.before, link.repeated)
    ):
        raise PackError("M17 continuation does not bind its verified prefix or fresh headroom.")
    if link.recovered_request is None:
        if entries[: len(old)] != old or prior.report.held_usd:
            raise PackError("M17 continuation lost the immutable prefix or a pending hold.")
    elif (
        not old
        or link.recovered_request != len(old)
        or not prior.report.held_usd
        or entries[: len(old) - 1] != old[:-1]
        or entries[len(old) - 1].settlement is None
        or entries[len(old) - 1].lookups[:-1] != old[-1].lookups
        or entries[len(old) - 1].model_copy(
            update={
                "lookups": old[-1].lookups,
                "settlement": None,
                "step_sha256": None,
                "policy_version": None,
                "result_code": None,
            }
        )
        != old[-1]
    ):
        raise PackError(
            "The late receipt failed to preserve the original reservation and response."
        )


def _replay(
    plan: Plan,
    cases: dict[str, Case],
    launch: Launch,
    link: Link | None,
    prior: Replay | None,
    entries: tuple[Entry, ...],
    ending: End | None,
    original: str,
) -> Replay:
    settled = Decimal(0)
    held = Decimal(0)
    seen: set[str] = set()
    drivers: dict[str, Driver] = {}
    requests: dict[str, list[Entry]] = {}
    position = 0
    segment_start = Decimal(0)
    offer = launch.before
    active_driver: Driver | None = None
    just_cancelled = False
    compatible = _compatible(plan, launch.before, launch.repeated)
    for item in entries:
        if held or position >= launch.count or (not compatible and prior is None):
            raise PackError(
                "Dispatch followed an unsettled hold, blocked preflight or frozen horizon."
            )
        if link is not None and item.physical == link.previous_requests + 1:
            offer, segment_start = link.before, settled
        elif just_cancelled and (link is None or item.physical > link.previous_requests):
            raise PackError("A billed cancellation requires an independently bound continuation.")
        row = plan.ordered[position]
        if active_driver is None:
            active_driver = Driver.start(cases[row.task_id], launch.run_id, row.assignment_id)
            drivers[row.assignment_id] = active_driver
        current = active_driver
        body = current.request(plan)
        reference = _new_entry(plan, launch, row, current, item.physical, body)
        fields = (
            "physical",
            "assignment_id",
            "logical",
            "request_id",
            "request_sha256",
            "request_bytes",
            "reserve_usd",
        )
        if (
            any(getattr(item, key) != getattr(reference, key) for key in fields)
            or (
                (link is None or item.physical > link.previous_requests)
                and not _quote(plan, launch, offer, row.phase, settled, settled - segment_start)
            )
            or len(current.steps) >= row.action_cap
        ):
            raise PackError("A reservation differs from independent request or budget replay.")
        if (
            link is not None
            and item.physical == link.previous_requests + 1
            and item.request_sha256 != link.next_request_sha256
        ):
            raise PackError(
                "The first continuation dispatch differs from its approved next request."
            )
        _check_lookups(item)
        requests.setdefault(row.assignment_id, []).append(item)
        receipt = item.settlement
        if receipt is None:
            held = item.reserve_usd
            if any(
                value is not None
                for value in (item.step_sha256, item.policy_version, item.result_code)
            ):
                raise PackError("An unsettled request cannot advance the simulator.")
            continue
        _receipt(plan, item, receipt, seen)
        replayed = _with_receipt(current, item, receipt)
        if replayed != item or (
            receipt.cancelled
            and any(
                value is not None
                for value in (item.step_sha256, item.policy_version, item.result_code)
            )
        ):
            raise PackError("The stored action application differs from independent replay.")
        seen.add(receipt.generation.meter.generation)
        settled += receipt.generation.meter.cost_usd
        just_cancelled = receipt.cancelled
        if current.frame.terminal:
            position += 1
            active_driver = None
    if link is not None and len(entries) == link.previous_requests:
        offer, segment_start = link.before, settled
        upcoming = _next_digest(plan, cases, launch, position, active_driver)
        if upcoming != link.next_request_sha256:
            raise PackError("The offline continuation request commitment differs from replay.")
    active = plan.ordered[position].assignment_id if position < launch.count else None
    stop = ending or End(reason="interrupted", assignment_id=active)
    _validate_stop(
        plan,
        launch,
        entries,
        held,
        stop,
        active,
        settled,
        segment_start,
        offer,
        compatible or link is not None,
        seen,
    )
    trace = _summarize(plan, drivers, requests, stop)
    report = Report(
        plan_sha256=plan.sha256,
        journal_sha256=original,
        ending=stop,
        settled_usd=settled,
        held_usd=held,
        simulated_account_reconciled=not held
        and stop.ending_key_usage_usd is not None
        and stop.ending_key_usage_usd - offer.key_usage_usd == settled - segment_start,
        trace=trace,
    )
    return Replay(report, launch, entries, position, active_driver, seen, link)


def _next_digest(
    plan: Plan, cases: dict[str, Case], launch: Launch, index: int, driver: Driver | None
) -> str | None:
    if index == launch.count:
        return None
    row = plan.ordered[index]
    current = driver or Driver.start(cases[row.task_id], launch.run_id, row.assignment_id)
    return digest(current.request(plan))


def _validate_stop(
    plan: Plan,
    launch: Launch,
    entries: tuple[Entry, ...],
    held: Decimal,
    stop: End,
    active: str | None,
    settled: Decimal,
    segment_start: Decimal,
    offer: Offer,
    compatible: bool,
    seen: set[str],
) -> None:
    reason = stop.reason
    active_phase = next((row.phase for row in plan.ordered if row.assignment_id == active), None)
    last = entries[-1] if entries else None
    matched = (
        stop.ending_key_usage_usd is not None
        and stop.ending_key_usage_usd - offer.key_usage_usd == settled - segment_start
    )
    evidence: dict[EndReason, bool] = {
        "complete": active is None and not held and matched,
        "ledger_discrepancy": active is None
        and not held
        and stop.ending_key_usage_usd is not None
        and not matched,
        "interrupted": stop.ending_key_usage_usd is None,
        "preflight_blocked": not entries and not compatible,
        "budget_guard": active_phase is not None
        and not held
        and not _quote(plan, launch, offer, active_phase, settled, settled - segment_start),
        "provider_timeout": bool(
            held and last and last.dispatched and last.response is None and not last.lookups
        ),
        "settlement_unavailable": bool(
            held
            and last
            and last.response is not None
            and last.lookups
            and all(row.outcome == "pending" for row in last.lookups)
        ),
        "invalid_receipt": False,
        "cancelled": bool(not held and last and last.settlement and last.settlement.cancelled),
        "input_limit": active is not None and not held,
    }
    if held and last and last.lookups:
        lookup = last.lookups[-1]
        if lookup.receipt is not None:
            try:
                _receipt(plan, last, lookup.receipt, seen)
            except (PackError, CollectionBlocked):
                evidence["invalid_receipt"] = True
        evidence["invalid_receipt"] |= lookup.outcome == "unknown_category"
    if stop.assignment_id != active or not evidence[reason]:
        raise PackError("The stated run disposition does not match the independent replay.")


def _summarize(
    plan: Plan, drivers: dict[str, Driver], entries: dict[str, list[Entry]], stop: End
) -> tuple[Trace, ...]:
    results = []
    stop_states: dict[EndReason, Status] = {
        "budget_guard": "budget_interrupted",
        "preflight_blocked": "admission_blocked",
        "provider_timeout": "provider_failed",
        "settlement_unavailable": "provider_failed",
        "invalid_receipt": "provider_failed",
        "cancelled": "provider_failed",
    }
    for row in plan.ordered:
        current = drivers.get(row.assignment_id)
        score = None
        terminal = None
        status: Status = "not_run"
        if current and current.frame.terminal:
            outcome = current.session.finalise()
            terminal = outcome.final_state.terminal
            score = evaluate(current.case.spec, current.case.expected, outcome)
            status = "score_valid" if score.valid else "score_invalid"
            if not score.valid:
                score = None
        elif row.assignment_id == stop.assignment_id:
            status = stop_states.get(stop.reason, "infrastructure_interrupted")
        results.append(
            Trace(
                assignment=row,
                status=status,
                terminal=terminal,
                score=score,
                steps=tuple(current.steps) if current else (),
                findings=current.findings(scored=score is not None) if current else (),
                entries=tuple(entries.get(row.assignment_id, ())),
            )
        )
    return tuple(results)


def verify_run(
    plan: Plan, cases: dict[str, Case], root: Path, parents: tuple[Path, ...] = ()
) -> Report:
    return _read_run(plan, cases, root, parents).report


def recover_fixture(
    plan: Plan,
    cases: dict[str, Case],
    previous: Path,
    root: Path,
    client: Fixture,
    *,
    expected_journal_sha256: str,
    expected_report_sha256: str,
    receipt: Receipt | None = None,
    parents: tuple[Path, ...] = (),
) -> None:
    if (
        type(client) is not Fixture
        or client.plan != plan
        or root.resolve().is_relative_to(previous.resolve())
    ):
        raise PackError("Choose an isolated synthetic continuation directory.")
    prior = _read_run(plan, cases, previous, parents)
    report, launch = prior.report, prior.launch
    if (
        report.journal_sha256 != expected_journal_sha256
        or digest(encode(report)) != expected_report_sha256
        or prior.position >= launch.count
        or report.ending.reason in ("preflight_blocked", "ledger_discrepancy", "invalid_receipt")
        or bool(report.held_usd) != (receipt is not None)
    ):
        raise PackError(
            "The synthetic continuation requires the exact stopped run and hold disposition."
        )
    before, repeated = client.inspect(), client.inspect()
    if not _compatible(plan, before, repeated):
        raise PackError("Synthetic continuation preflight changed.")
    entries = list(prior.entries)
    settled = report.settled_usd
    position, current = prior.position, prior.driver
    recovered_seq = None
    if receipt is not None:
        if not entries or current is None:
            raise PackError("The late receipt has no retained reservation.")
        last = entries[-1]
        _receipt(plan, last, receipt, prior.seen)
        last = last.model_copy(
            update={"lookups": (*last.lookups, Lookup(outcome="receipt", receipt=receipt))}
        )
        entries[-1] = _with_receipt(current, last, receipt)
        prior.seen.add(receipt.generation.meter.generation)
        settled += receipt.generation.meter.cost_usd
        recovered_seq = last.physical
        if current.frame.terminal:
            position += 1
            current = None
    next_sha = _next_digest(plan, cases, launch, position, current)
    link = Link(
        previous_journal_sha256=expected_journal_sha256,
        previous_report_sha256=expected_report_sha256,
        resume_plan_sha256=plan.sha256,
        previous_requests=len(prior.entries),
        recovered_request=recovered_seq,
        next_request_sha256=next_sha,
        previous_simulated_spend_usd=report.settled_usd,
        before=before,
        repeated=repeated,
    )
    with _db(root, fresh=True) as db:
        _meta(db, launch, "launch")
        _meta(db, link, "link")
        with db:
            db.executemany(
                "INSERT INTO turn VALUES (?,?)", [(item.physical, encode(item)) for item in entries]
            )
        ending = _drive(
            db,
            plan,
            cases,
            launch,
            client,
            before,
            index=position,
            driver=current,
            physical=len(entries),
            settled=settled,
            seen=prior.seen,
        )
        if ending.reason != "interrupted":
            _meta(db, ending, "end")
