"""Preflight, collect or independently replay the approved Kimi commissioning block."""

import json
import sqlite3
from argparse import ArgumentParser
from os import getenv
from pathlib import Path

from policyshift.dataset import PackError
from policyshift.study.plan import load
from policyshift.study_live.collection import cohort, collect, verify
from policyshift.study_live.continuation import resume
from policyshift.study_live.recovery import prepare
from policyshift.study_live.settlement import Client, check_preflight


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preflight", "collect"):
        command = commands.add_parser(name)
        command.add_argument("--qa", type=Path, required=True)
        command.add_argument("--historical-journal", type=Path, required=True)
        if name == "collect":
            command.add_argument("--run", type=Path, required=True)
    read = commands.add_parser("verify")
    read.add_argument("--run", type=Path, required=True)
    recovery = commands.add_parser("prepare-continuation")
    recovery.add_argument("--run", type=Path, required=True)
    recovery.add_argument("--reconciliation", type=Path, required=True)
    recovery.add_argument("--output", type=Path, required=True)
    continuation = commands.add_parser("resume")
    continuation.add_argument("--run", type=Path, required=True)
    continuation.add_argument("--reconciliation", type=Path, required=True)
    continuation.add_argument("--proposal", type=Path, required=True)
    continuation.add_argument("--output", type=Path, required=True)
    continuation.add_argument("--qa", type=Path, required=True)
    args = parser.parse_args()
    try:
        plan, tasks = load(args.dataset, args.plan, getattr(args, "qa", None))
        cohort(plan)
        if args.command == "prepare-continuation":
            if any(
                args.output.resolve().is_relative_to(path.resolve())
                for path in (args.dataset, args.plan, args.run)
            ):
                raise PackError("Choose a new output directory outside the original inputs.")
            proposal = prepare(plan, tasks, args.run, args.reconciliation, args.output)
            print(
                json.dumps(proposal.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            )
            return
        if args.command == "resume":
            if any(
                args.output.resolve().is_relative_to(path.resolve())
                for path in (args.dataset, args.plan, args.run, args.qa)
            ):
                raise PackError("Choose a new output directory outside the verified inputs.")
            client = Client(getenv("OPENROUTER_API_KEY", ""))
            report = resume(
                plan, tasks, args.run, args.reconciliation, args.proposal, args.output, client
            )
        elif args.command in ("collect", "preflight"):
            if args.command == "collect" and (
                args.run.exists()
                or any(
                    args.run.resolve().is_relative_to(path.resolve())
                    for path in (args.dataset, args.plan, args.qa)
                )
            ):
                raise PackError("Choose a new run directory outside the verified inputs.")
            client = Client(getenv("OPENROUTER_API_KEY", ""))
            preflight = check_preflight(plan, client, args.historical_journal)
            if args.command == "preflight":
                result = preflight.model_dump(mode="json")
                print(json.dumps(result, sort_keys=True, separators=(",", ":")))
                return
            report = collect(plan, tasks, args.run, client, preflight)
        else:
            report = verify(plan, tasks, args.run)
        result = report.model_dump(mode="json", exclude={"assignment_results"})
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    if report.ending.reason or not report.account_reconciled:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
