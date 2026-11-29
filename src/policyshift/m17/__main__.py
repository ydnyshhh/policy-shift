"""Offline CLI for the M17.0 protocol. No provider client is registered."""

import argparse
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import cast

from policyshift.dataset import PackError, _read, _reject_alias
from policyshift.m17.analysis import analyse, write_analysis
from policyshift.m17.figures import write_figures
from policyshift.m17.journal import (
    Fixture,
    FixtureFault,
    Receipt,
    collect,
    recover_fixture,
    verify_run,
)
from policyshift.m17.plan import encode, freeze, load_inputs, verify_plan
from policyshift.m17.projection import Review, approved_synthetic, candidate, draft


def _write(path: Path, content: bytes) -> None:
    _reject_alias(path.parent)
    with path.open("xb") as output:
        output.write(content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default="artifacts/m12-v2/dataset", type=Path)
    parser.add_argument("--qa", default="artifacts/m12-v2/qa-final", type=Path)
    parser.add_argument(
        "--historical-route", default="configs/experiments/m17-wafer-historical.json", type=Path
    )
    command = parser.add_subparsers(dest="command", required=True)
    command.add_parser("freeze").add_argument("--output", required=True, type=Path)
    command.add_parser("verify-plan").add_argument("--plan", required=True, type=Path)
    run = command.add_parser("dry-run")
    run.add_argument("--plan", required=True, type=Path)
    run.add_argument("--output", required=True, type=Path)
    run.add_argument("--count", default=120, type=int)
    run.add_argument("--cap", default="18", type=Decimal)
    run.add_argument(
        "--fault",
        default="none",
        choices=(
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
        ),
    )
    run.add_argument("--at", default=1, type=int)
    for name in (
        "verify-run",
        "analyse",
        "plot",
        "reviewer-projection",
        "synthetic-candidate",
        "recover-fixture",
    ):
        sub = command.add_parser(name)
        pending = name == "reviewer-projection"
        sub.add_argument("--plan", required=True, type=Path)
        sub.add_argument("--run", required=not pending, type=Path)
        sub.add_argument(
            "--parent", action="append", default=[], type=Path, help="oldest prior segment first"
        )
        sub.add_argument("--output", required=True, type=Path)
        if pending:
            sub.add_argument("--review", type=Path)
        if name == "recover-fixture":
            sub.add_argument("--previous-journal-sha256", required=True)
            sub.add_argument("--previous-report-sha256", required=True)
            sub.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    try:
        plan, cases = load_inputs(args.dataset, args.qa, args.historical_route)
        action = args.command
        if action == "freeze":
            freeze(plan, args.output)
        else:
            verify_plan(plan, args.plan)
            if action == "dry-run":
                fixture = Fixture(plan, fault=cast(FixtureFault, args.fault), at=args.at)
                collect(plan, cases, args.output, fixture, count=args.count, cap=args.cap)
                evidence = verify_run(plan, cases, args.output)
                print(
                    f"Synthetic dry run {evidence.ending.reason}, "
                    f"{len(fixture.dispatches)} fixture dispatches."
                )
            elif action == "recover-fixture":
                receipt = Receipt.model_validate_json(_read(args.receipt)) if args.receipt else None
                recover_fixture(
                    plan,
                    cases,
                    args.run,
                    args.output,
                    Fixture(plan),
                    expected_journal_sha256=args.previous_journal_sha256,
                    expected_report_sha256=args.previous_report_sha256,
                    receipt=receipt,
                    parents=tuple(args.parent),
                )
            elif action == "reviewer-projection" and not args.run and not args.review:
                _write(args.output, encode(draft(plan)))
            elif action != "verify-plan":
                if not args.run or (action == "reviewer-projection" and not args.review):
                    raise PackError(
                        "A synthetic projection requires a run and an independent review record."
                    )
                report = verify_run(plan, cases, args.run, tuple(args.parent))
                if action == "verify-run":
                    _write(args.output, encode(report))
                else:
                    result = analyse(plan, report, cases)
                    if action == "analyse":
                        write_analysis(result, args.output)
                    elif action == "plot":
                        write_figures(result, args.output)
                    else:
                        view = candidate(plan, report, result)
                        if action == "synthetic-candidate":
                            _write(args.output, encode(view))
                        else:
                            review = Review.model_validate_json(_read(args.review))
                            _write(args.output, encode(approved_synthetic(plan, view, review)))
        print(f"{action}: {plan.sha256} · offline · zero paid calls")
    except (OSError, ValueError, InvalidOperation) as exc:
        parser.exit(1, f"M17 offline verification failed: {exc}\n")


if __name__ == "__main__":
    main()
