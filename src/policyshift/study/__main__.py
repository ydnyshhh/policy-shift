"""Freeze and verify the M14 plan or exercise it with offline fixtures."""

import json
from argparse import ArgumentParser
from pathlib import Path

from policyshift.dataset import PackError
from policyshift.study.offline import execute, verify
from policyshift.study.plan import freeze, load


def _separate(output: Path, *inputs: Path) -> None:
    if any(output.resolve().is_relative_to(item.resolve()) for item in inputs):
        raise PackError("Choose a new output directory outside the input trees.")


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("freeze")
    build.add_argument("--qa", type=Path, required=True)
    build.add_argument("--historical-route", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("verify-plan")
    check.add_argument("--qa", type=Path, required=True)
    check.add_argument("--plan", type=Path, required=True)
    dry = commands.add_parser("dry-run")
    dry.add_argument("--plan", type=Path, required=True)
    dry.add_argument("--output", type=Path, required=True)
    dry.add_argument("--simulate-unknown-at", type=int)
    verify_dry = commands.add_parser("verify-dry-run")
    verify_dry.add_argument("--plan", type=Path, required=True)
    verify_dry.add_argument("--run", type=Path, required=True)

    args = parser.parse_args()
    try:
        if args.command == "freeze":
            _separate(args.output, args.dataset, args.qa)
            plan = freeze(args.dataset, args.qa, args.historical_route, args.output)
        else:
            plan, tasks = load(args.dataset, args.plan, getattr(args, "qa", None))
        result = {
            "plan_sha256": plan.sha256,
            "assigned": len(plan.assignments),
            "review_status": plan.review_status,
            "approval_status": plan.approval_status,
            "approved_usd_micros": plan.budget.approved_usd_micros,
        }
        if args.command in ("dry-run", "verify-dry-run"):
            if args.command == "dry-run":
                _separate(args.output, args.dataset, args.plan)
                if args.simulate_unknown_at is not None and args.simulate_unknown_at < 1:
                    raise PackError("The synthetic failure turn must be positive.")
                summary = execute(plan, tasks, args.output, args.simulate_unknown_at)
            else:
                summary = verify(plan, tasks, args.run)
            result = summary.model_dump(mode="json")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
