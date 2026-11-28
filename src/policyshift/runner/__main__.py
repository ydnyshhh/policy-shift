"""Freeze, collect, independently verify and analyse an offline mock experiment."""

import json
import sqlite3
from argparse import ArgumentParser
from pathlib import Path

from policyshift.dataset import PackError
from policyshift.runner.analysis import report, write_report
from policyshift.runner.collect import collect, verify
from policyshift.runner.plan import Settings, freeze, load_plan, read_json


def _separate(output: Path, *inputs: Path) -> None:
    if any(output.resolve().is_relative_to(source.resolve()) for source in inputs):
        raise PackError("Choose a separate output directory outside the input trees.")


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    configure = commands.add_parser("freeze")
    configure.add_argument("--settings", type=Path, required=True)
    configure.add_argument("--qa", type=Path, required=True)
    configure.add_argument("--output", type=Path, required=True)
    for name in ("collect", "verify", "analyze"):
        command = commands.add_parser(name)
        command.add_argument("--plan", type=Path, required=True)
        command.add_argument("--run", type=Path, required=True)
        if name == "collect":
            command.add_argument("--resume", action="store_true")
        if name == "analyze":
            command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    result: dict[str, object]
    exit_code = 0
    try:
        if args.command == "freeze":
            _separate(args.output, args.dataset, args.qa)
            settings = Settings.model_validate_json(read_json(args.settings))
            plan = freeze(args.dataset, args.qa, settings, args.output)
            result = {
                "plan_sha256": plan.sha256,
                "assigned": len(plan.assignments),
                "provider": plan.provider,
                "review_status": plan.review_status,
            }
        else:
            plan, tasks = load_plan(args.dataset, args.plan)
            if args.command == "collect":
                _separate(args.run, args.dataset, args.plan)
                run_id, rows = collect(plan, tasks, args.run, resume=args.resume)
                if any(
                    row.status != "evaluated" or not row.outcome or not row.outcome.valid
                    for row in rows
                ):
                    exit_code = 2
            else:
                run_id, rows = verify(plan, tasks, args.run)
            summary = report(plan, run_id, rows)
            if args.command == "analyze":
                _separate(args.output, args.dataset, args.plan, args.run)
                write_report(summary, rows, args.output)
            result = summary.model_dump(
                exclude={
                    "by_family",
                    "by_variant",
                    "by_family_variant",
                    "matched_by_family",
                    "blocks",
                }
            )
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    if exit_code:
        raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
