"""Launch only the approved, reconciled continuation in a linked local journal."""

import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from policyshift.dataset import PackError, _json_line, _read
from policyshift.procedural.spec import digest
from policyshift.runner.environment import Task
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study.plan import Plan
from policyshift.study_live import collection
from policyshift.study_live.collection import (
    Continuation,
    Launch,
    Report,
    _drive,
    _encode,
    _reservation_fits,
    _write_report,
)
from policyshift.study_live.recovery import Receipt, recovered
from policyshift.study_live.settlement import Client, Preflight, validate_settlement


def resume(
    plan: Plan,
    tasks: dict[str, Task],
    original: Path,
    reconciliation: Path,
    approved_proposal: Path,
    output: Path,
    client: Client,
) -> Report:
    if output.exists() or output.resolve().is_relative_to(original.resolve()):
        raise PackError("Choose a new continuation directory outside the original run.")
    raw_proposal = _read(approved_proposal)
    proposal_sha = digest(raw_proposal)
    if proposal_sha != collection.APPROVED_CONTINUATION:
        raise CollectionBlocked("continuation_proposal_is_outside_approval")
    with recovered(plan, tasks, original, reconciliation) as (proposal, prior, copy):
        first = proposal.next_request
        if (
            raw_proposal != _json_line(proposal.model_dump(mode="json"))
            or first is None
            or first.ordinal != prior.requests_reserved + 1
        ):
            raise PackError("The independently recovered proposal disagrees with approval.")
        raw_receipt = _read(reconciliation)
        if digest(raw_receipt) != proposal.reconciliation_sha256:
            raise PackError("The reconciliation record changed during preflight.")
        saved = Receipt.model_validate_json(raw_receipt)
        client.verify_route(structured_outputs=True)
        invoice = client.generation(saved.generation)
        validate_settlement(saved.generation_verification.meter, invoice)
        usage, byok, remaining = client.key_usage()
        baseline = Preflight(
            key_usage_usd=usage,
            key_byok_usage_usd=byok,
            key_remaining_usd=remaining,
            historical_matches=(invoice,),
        )
        if not _reservation_fits(prior.settled_usd, Decimal(0), baseline, prior.settled_usd):
            raise CollectionBlocked("budget_guard_stopped_before_dispatch")
        segment = Continuation(
            proposal_sha256=proposal_sha,
            original_journal_sha256=proposal.original_journal_sha256,
            reconciliation_sha256=proposal.reconciliation_sha256,
            prior_requests=prior.requests_reserved,
            prior_spend_usd=prior.settled_usd,
            first_assignment_id=first.assignment_id,
            first_request_sha256=first.sha256,
            first_request_bytes=first.bytes,
            preflight=baseline,
        )
        output.mkdir(parents=True)
        with closing(sqlite3.connect(output / "commissioning.sqlite3")) as conn:
            copy.backup(conn)
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                conn.execute("CREATE TABLE continuation (body TEXT NOT NULL)")
                conn.execute("INSERT INTO continuation VALUES (?)", (_encode(segment),))
                conn.execute("DELETE FROM ending")
            (raw_launch,) = conn.execute("SELECT body FROM launch").fetchone()
            launch = Launch.model_validate_json(raw_launch)
            print(
                f"Live preflight passed. Continuing at request {first.ordinal} "
                f"with USD {prior.settled_usd} counted toward the cumulative cap.",
                flush=True,
            )
            _drive(conn, plan, tasks, launch, client, segment)
    if digest(_read(original / "commissioning.sqlite3")) != proposal.original_journal_sha256:
        raise PackError("The original journal changed during continuation.")
    return _write_report(plan, tasks, output)
