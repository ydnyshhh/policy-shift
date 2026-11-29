"""Export verified local dashboard and RL taskset data."""

from argparse import ArgumentParser
from pathlib import Path

from policyshift.dataset import PackError, _json_line, _reject_alias
from policyshift.research.dashboard import RunInput, build_index, projection_candidate
from policyshift.research.rl import export_taskset


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    dashboard = commands.add_parser("dashboard")
    for name in ("legacy-dataset", "legacy-qa", "procedural-dataset", "procedural-qa", "output"):
        dashboard.add_argument(f"--{name}", type=Path, required=True)
    for name in ("plan", "run", "followup", "projection-approval"):
        dashboard.add_argument(f"--{name}", type=Path)
    candidate = commands.add_parser("projection-candidate")
    for name in ("procedural-dataset", "procedural-qa", "plan", "run", "output"):
        candidate.add_argument(f"--{name}", type=Path, required=True)
    candidate.add_argument("--followup", type=Path)
    taskset = commands.add_parser("taskset")
    taskset.add_argument("--dataset", type=Path, required=True)
    taskset.add_argument("--kind", choices=("legacy", "procedural"), required=True)
    taskset.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "taskset":
            exported = export_taskset(args.dataset, args.kind, args.output)
            print(f"Exported {len(exported.tasks)} tasks.")
            return
        run_paths = (args.plan, args.run, args.followup)
        sources: tuple[Path | None, ...] = (args.procedural_dataset, args.procedural_qa, *run_paths)
        reviewed = None
        if args.command == "dashboard":
            sources += (args.legacy_dataset, args.legacy_qa, args.projection_approval)
            if any(path is not None for path in (*run_paths, args.projection_approval)):
                if None in (args.plan, args.run, args.projection_approval):
                    raise PackError(
                        "An approved projection requires the plan, run and review record."
                    )
                reviewed = (RunInput(args.plan, args.run, args.followup), args.projection_approval)
        if any(
            args.output.resolve().is_relative_to(path.resolve())
            for path in sources
            if path is not None
        ):
            raise PackError("Choose a fresh output file outside the verified inputs.")
        _reject_alias(args.output.parent)
        if args.command == "projection-candidate":
            projection = projection_candidate(
                args.procedural_dataset,
                args.procedural_qa,
                RunInput(args.plan, args.run, args.followup),
            )
            with args.output.open("xb") as target:
                target.write(_json_line(projection.model_dump(mode="json")))
            print(f"Prepared {projection.projection.scope} for manual review.")
            return
        index = build_index(
            args.legacy_dataset,
            args.legacy_qa,
            args.procedural_dataset,
            args.procedural_qa,
            reviewed_run=reviewed,
        )
        with args.output.open("xb") as target:
            target.write(_json_line(index.model_dump(mode="json")))
        print(
            f"Exported {len(index.datasets)} datasets "
            f"and {len(index.procedural_profiles)} profiles."
        )
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
