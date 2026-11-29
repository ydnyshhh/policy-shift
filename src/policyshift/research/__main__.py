"""Export verified local dashboard and RL taskset data."""

from argparse import ArgumentParser
from pathlib import Path

from policyshift.dataset import PackError, _json_line, _reject_alias
from policyshift.research.dashboard import RunInput, build_index, projection_candidate
from policyshift.research.rl import export_taskset
from policyshift.research.studies import Input as StudyInput
from policyshift.research.studies import StudyId
from policyshift.research.studies import candidate as study_candidate


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    dashboard = commands.add_parser("dashboard")
    for name in ("legacy-dataset", "legacy-qa", "procedural-dataset", "procedural-qa", "output"):
        dashboard.add_argument(f"--{name}", type=Path, required=True)
    for name in ("plan", "run", "followup", "projection-approval"):
        dashboard.add_argument(f"--{name}", type=Path)
    dashboard.add_argument("--paired-studies", action="store_true")
    for name in ("m14-run", "m14-review", "m142-run", "m142-review"):
        dashboard.add_argument(f"--{name}", type=Path)
    candidate = commands.add_parser("projection-candidate")
    for name in ("procedural-dataset", "procedural-qa", "plan", "run", "output"):
        candidate.add_argument(f"--{name}", type=Path, required=True)
    candidate.add_argument("--followup", type=Path)
    candidate.add_argument("--study-id", choices=("M14", "M14.2"))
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
        study_approvals: list[tuple[StudyInput, Path]] | None = None
        if args.command == "dashboard":
            sources += (args.legacy_dataset, args.legacy_qa, args.projection_approval)
            pairs: tuple[tuple[StudyId, Path | None, Path | None, Path | None], ...] = (
                ("M14", args.m14_run, args.m14_review, None),
                ("M14.2", args.m142_run, args.m142_review, args.followup),
            )
            sources += (args.m14_run, args.m14_review, args.m142_run, args.m142_review)
            if args.paired_studies:
                if args.run is not None or args.projection_approval is not None:
                    raise PackError("Use the independent M14 and M14.2 review options.")
                study_approvals = []
                for study_id, run, approval, followup in pairs:
                    if run is None and approval is None:
                        continue
                    if (
                        run is None
                        or approval is None
                        or args.plan is None
                        or (study_id == "M14.2" and followup is None)
                    ):
                        raise PackError(f"{study_id} requires its run, plan and review record.")
                    study_approvals.append(
                        (StudyInput(study_id, args.plan, run, followup), approval)
                    )
            elif any(path is not None for _, run, approval, _ in pairs for path in (run, approval)):
                raise PackError("Independent study approvals require --paired-studies.")
            elif any(path is not None for path in (*run_paths, args.projection_approval)):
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
            if args.study_id is not None:
                paired = study_candidate(
                    args.procedural_dataset,
                    args.procedural_qa,
                    StudyInput(args.study_id, args.plan, args.run, args.followup),
                )
                with args.output.open("xb") as target:
                    target.write(_json_line(paired.model_dump(mode="json")))
                print(f"Prepared {paired.study.study_id} for manual review.")
                return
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
            study_approvals=tuple(study_approvals) if study_approvals is not None else None,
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
