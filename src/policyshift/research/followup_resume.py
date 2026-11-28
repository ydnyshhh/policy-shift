"""Continue only the approved request-35 proposal in a new linked journal."""

import sqlite3
from argparse import ArgumentParser
from collections.abc import Iterator
from contextlib import closing, contextmanager
from os import getenv
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

from policyshift.dataset import PackError, _json_line, _read, _reject_alias
from policyshift.procedural.spec import digest
from policyshift.research.followup import Followup, build
from policyshift.research.followup import verify as verify_plan
from policyshift.research.followup_attribution import ApprovalProposal
from policyshift.research.followup_live import (
    JOURNAL,
    LIVE,
    ROOT,
    FollowupClient,
    Launch,
    Report,
    Segment,
    _drive,
    _fits,
    _prefix_sha256,
    _read_segment,
    _scope,
    _verify,
    preflight,
    verify,
)
from policyshift.research.followup_recovery import BillingAudit, LateReceipt, prepare
from policyshift.runner.environment import Task
from policyshift.runner.plan import read_json
from policyshift.smoke.collector import CollectionBlocked
from policyshift.study.plan import load
from policyshift.study_live.collection import Ending, _encode
from policyshift.study_live.settlement import Generation

APPROVED_CONTINUATION = "2152c7d2d54061eecd0fbaeae86095c4b1b9046afb4a52b800b3afe7c626859a"
RESUMED = ROOT / "followup-resumed"


@contextmanager
def recovered(
    plan: Followup,
    tasks: dict[str, Task],
    original: Path,
    receipt_file: Path,
    audit_file: Path,
    proposal_file: Path,
) -> Iterator[tuple[ApprovalProposal, sqlite3.Connection]]:
    _scope(plan)
    approved = read_json(proposal_file)
    if digest(approved) != APPROVED_CONTINUATION:
        raise CollectionBlocked("followup_continuation_proposal_outside_approval")
    approval = ApprovalProposal.model_validate_json(approved)
    prefix = approval.stopped_prefix
    if (
        prefix.frozen_plan_sha256 != plan.sha256
        or prefix.next_request.ordinal != prefix.recovered_requests + 1
        or prefix.remaining != plan.assignments[2:]
        or approval.maximum_additional_spend_usd
        != prefix.cumulative_cap_usd - prefix.verified_spend_usd
        or approval.original_gap.residual_usd
        or approval.latest_audited_gap.residual_usd
        or approval.latest_audited_gap.unmatched_key_usage_usd != prefix.unattributed_usd
    ):
        raise PackError("The continuation proposal does not match the frozen scope.")
    with TemporaryDirectory() as scratch:
        check = Path(scratch) / "prefix"
        if prepare(plan, tasks, original, receipt_file, audit_file, check) != prefix:
            raise PackError("The stopped prefix differs from the approved proposal.")
        expected = _read(check / "replayed-prefix.json")
    receipt_raw = read_json(receipt_file)
    audit_raw = read_json(audit_file)
    if (digest(receipt_raw), digest(audit_raw)) != (
        prefix.reconciliation_sha256,
        prefix.billing_audit_sha256,
    ):
        raise PackError("The retained settlement or audit changed during preflight.")
    receipt = LateReceipt.model_validate_json(receipt_raw)
    audit = BillingAudit.model_validate_json(audit_raw)
    journal = original / JOURNAL
    if digest(_read(journal)) != prefix.original_journal_sha256:
        raise PackError("The original follow-up journal changed.")
    with (
        closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(":memory:")) as copy,
    ):
        source.backup(copy)
        with copy:
            copy.execute(
                "UPDATE turn SET settlement=? WHERE seq=?",
                (_encode(receipt.settlement), receipt.request_seq),
            )
            end = Report.model_validate_json(expected).ending
            copy.execute("UPDATE ending SET body=?", (_encode(end),))
        actual = _verify(copy, plan, tasks)
        if (
            _json_line(actual.model_dump(mode="json")) != expected
            or actual.usage.cost_usd != prefix.verified_spend_usd
            or actual.held_usd
            or actual.ending.account_usage_after_usd != audit.key_usage_after_usd
        ):
            raise PackError("The reconstructed prefix failed independent replay.")
        yield approval, copy
    if (
        digest(_read(journal)) != prefix.original_journal_sha256
        or digest(_read(original / "summary.json")) != prefix.original_summary_sha256
    ):
        raise PackError("The original evidence changed during the linked run.")


def _launch(conn: sqlite3.Connection) -> Launch:
    return Launch.model_validate_json(conn.execute("SELECT body FROM launch").fetchone()[0])


def _controls(conn: sqlite3.Connection) -> tuple[Generation, ...]:
    return tuple(
        Generation.model_validate_json(raw)
        for (raw,) in conn.execute("SELECT settlement FROM turn ORDER BY seq DESC LIMIT 3")
    )


def checked_segment(
    client: FollowupClient, approval: ApprovalProposal, conn: sqlite3.Connection
) -> Segment:
    historical = _controls(conn)
    baseline = preflight(client, historical)
    prior = approval.stopped_prefix
    launch = _launch(conn)
    end = Ending.model_validate_json(conn.execute("SELECT body FROM ending").fetchone()[0])
    if (
        end.account_usage_after_usd is None
        or baseline.key_usage_usd < end.account_usage_after_usd
        or baseline.key_byok_usage_usd != end.account_byok_after_usd
    ):
        raise CollectionBlocked("key_usage_regressed_or_byok_changed_since_billing_audit")
    sleep(10)
    if client.key_usage() != (
        baseline.key_usage_usd,
        baseline.key_byok_usage_usd,
        baseline.key_remaining_usd,
    ):
        raise CollectionBlocked("saved_key_usage_changed_during_preflight")
    segment = Segment(
        approval_sha256=APPROVED_CONTINUATION,
        original_journal_sha256=prior.original_journal_sha256,
        prefix_sha256=_prefix_sha256(conn, prior.recovered_requests),
        prior_requests=prior.recovered_requests,
        prior_spend_usd=prior.verified_spend_usd,
        first_assignment=prior.next_request.cell.assignment.id,
        first_request_sha256=prior.next_request.body_sha256,
        first_request_bytes=prior.next_request.body_bytes,
        preflight=baseline,
    )
    if not _fits(segment.prior_spend_usd, launch, segment):
        raise CollectionBlocked("budget_guard_stopped_before_dispatch")
    return segment


def collect_linked(
    plan: Followup,
    tasks: dict[str, Task],
    copy: sqlite3.Connection,
    segment: Segment,
    root: Path,
    client: FollowupClient,
) -> Report:
    _scope(plan)
    _reject_alias(root.parent)
    if (
        segment.approval_sha256 != APPROVED_CONTINUATION
        or _prefix_sha256(copy, segment.prior_requests) != segment.prefix_sha256
        or copy.execute("SELECT count(*) FROM turn").fetchone() != (segment.prior_requests,)
    ):
        raise PackError("Linked launch has no verified stopped prefix.")
    launch = _launch(copy)
    root.mkdir()
    with closing(sqlite3.connect(root / JOURNAL)) as conn:
        copy.backup(conn)
        conn.execute("PRAGMA synchronous=FULL")
        with conn:
            conn.execute("CREATE TABLE continuation (body TEXT NOT NULL)")
            conn.execute("INSERT INTO continuation VALUES (?)", (_encode(segment),))
            conn.execute("DELETE FROM ending")
        _drive(conn, plan, tasks, launch, client, segment)
    report = verify(plan, tasks, root)
    with (root / "summary.json").open("xb") as target:
        target.write(_json_line(report.model_dump(mode="json")))
    return report


def verify_link(
    plan: Followup,
    tasks: dict[str, Task],
    approval: ApprovalProposal,
    copy: sqlite3.Connection,
    root: Path,
) -> Report:
    prior = approval.stopped_prefix
    path = root / JOURNAL
    _reject_alias(root)
    _reject_alias(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        segment = _read_segment(conn)
    if (
        segment is None
        or segment.approval_sha256 != APPROVED_CONTINUATION
        or segment.original_journal_sha256 != prior.original_journal_sha256
        or segment.prior_requests != prior.recovered_requests
        or segment.prior_spend_usd != prior.verified_spend_usd
        or segment.prefix_sha256 != _prefix_sha256(copy, prior.recovered_requests)
        or segment.first_assignment != prior.next_request.cell.assignment.id
        or segment.first_request_sha256 != prior.next_request.body_sha256
        or segment.first_request_bytes != prior.next_request.body_bytes
        or segment.preflight.historical_matches != _controls(copy)
    ):
        raise PackError("Linked summary does not trace to the exact approved continuation.")
    result = verify(plan, tasks, root)
    if _read(root / "summary.json") != _json_line(result.model_dump(mode="json")):
        raise PackError("The linked summary differs from independent replay.")
    return result


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "collect", "verify"))
    args = parser.parse_args()
    try:
        if args.command == "collect" and RESUMED.exists():
            raise CollectionBlocked("the_linked_run_directory_already_exists")
        parent, tasks = load(
            Path("artifacts/m12-v2/dataset"),
            Path("artifacts/m14/plan"),
            Path("artifacts/m12-v2/qa-final"),
        )
        plan = build(parent, tasks)
        verify_plan(plan, ROOT / "frozen-followup")
        with recovered(
            plan,
            tasks,
            LIVE,
            ROOT / "followup-read-only-reconciliation.json",
            ROOT / "followup-billing-audit.json",
            ROOT / "followup-request-35-attributed/proposal.json",
        ) as (approval, copy):
            if args.command == "verify":
                result = verify_link(plan, tasks, approval, copy, RESUMED)
            else:
                client = FollowupClient(getenv("OPENROUTER_API_KEY", ""))
                segment = checked_segment(client, approval, copy)
                print(
                    f"Route and three retained generation receipts verified. "
                    f"Key headroom USD {segment.preflight.key_remaining_usd}. "
                    f"Request {segment.prior_requests + 1}, "
                    f"prior spend USD {segment.prior_spend_usd}.",
                    flush=True,
                )
                if args.command == "preflight":
                    return
                result = collect_linked(plan, tasks, copy, segment, RESUMED, client)
                verify_link(plan, tasks, approval, copy, RESUMED)
        print(
            f"Settled {result.usage.settled} of {result.usage.reserved} reservations. "
            f"Spend USD {result.usage.cost_usd}. Held USD {result.held_usd}. "
            f"Key reconciled {result.account_reconciled}.",
            flush=True,
        )
        if result.ending.reason or not result.account_reconciled:
            raise SystemExit(2)
    except (OSError, ValueError, sqlite3.Error, CollectionBlocked) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
