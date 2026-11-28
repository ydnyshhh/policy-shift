"""Prepare, inspect, package and verify local Q14 review records."""

import json
from argparse import ArgumentParser
from collections import Counter
from pathlib import Path

from policyshift.review import load_selection
from policyshift.reviewer.bundle import (
    load_evidence,
    prepare_records,
    read_records,
    verify_release,
    write_release,
)
from policyshift.reviewer.lifecycle import review_status


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--qa", type=Path, required=True)
    parser.add_argument("--selection", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="Write pending records to a new directory.")
    prepare.add_argument("--output", type=Path, required=True)
    status = commands.add_parser("status", help="Check supplied records against current evidence.")
    status.add_argument("--reviews", type=Path, required=True)
    export = commands.add_parser("export", help="Write a local reviewer directory and ZIP.")
    export.add_argument("--reviews", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--approved", action="store_true", help="Require all Q14 records accepted.")
    verify = commands.add_parser("verify", help="Verify against the dataset, QA and ZIP contents.")
    verify.add_argument("--bundle", type=Path, required=True)
    verify.add_argument("--expected-sha256", help="Independently supplied SHA-256 of reviewer.zip.")
    args = parser.parse_args()

    try:
        if args.command in ("prepare", "export"):
            inputs = [args.dataset, args.qa]
            if args.command == "export":
                inputs.append(args.reviews)
            if any(args.output.resolve().is_relative_to(path.resolve()) for path in inputs):
                parser.error("Choose an output directory outside the input trees.")
        evidence = load_evidence(args.dataset, args.qa, load_selection(args.selection))
        result: dict[str, object]
        if args.command == "prepare":
            prepare_records(evidence, args.output)
            result = {"counts": {"review_pending": len(evidence.bindings)}}
        elif args.command == "status":
            records = read_records(evidence, args.reviews)
            tasks = {
                binding.task_id: review_status(binding, records[binding.task_id])
                for binding in evidence.bindings
            }
            result = {"counts": dict(Counter(tasks.values())), "tasks": tasks}
        else:
            if args.command == "export":
                manifest, digest = write_release(
                    evidence, args.reviews, args.output, approved=args.approved
                )
            else:
                manifest, digest = verify_release(evidence, args.bundle, args.expected_sha256)
            result = {
                "archive_sha256": digest,
                "automated_status": manifest.automated_status,
                "draft": manifest.draft,
                "counts": dict(Counter(task.status for task in manifest.tasks)),
            }
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
