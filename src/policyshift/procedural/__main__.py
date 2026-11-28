"""Build, qualify, and replay the offline procedural-v2 development pack."""

import json
from argparse import ArgumentParser
from pathlib import Path

from policyshift.core import unique_json_keys
from policyshift.dataset import PackError, _read
from policyshift.procedural.oracle import evaluate
from policyshift.procedural.pack import build, load_config, verify, write
from policyshift.procedural.qa import run_qa, verify_qa
from policyshift.procedural.runtime import Episode


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build_cmd = commands.add_parser("build")
    build_cmd.add_argument("--config", type=Path, required=True)
    build_cmd.add_argument("--output", type=Path, required=True)
    verify_cmd = commands.add_parser("verify")
    verify_cmd.add_argument("--dataset", type=Path, required=True)
    qa_cmd = commands.add_parser("qa")
    qa_cmd.add_argument("--dataset", type=Path, required=True)
    qa_cmd.add_argument("--output", type=Path, required=True)
    verify_qa_cmd = commands.add_parser("verify-qa")
    verify_qa_cmd.add_argument("--dataset", type=Path, required=True)
    verify_qa_cmd.add_argument("--qa", type=Path, required=True)
    replay_cmd = commands.add_parser("replay")
    replay_cmd.add_argument("--dataset", type=Path, required=True)
    replay_cmd.add_argument("--episode", type=Path, required=True)
    args = parser.parse_args()

    result: dict[str, object]
    try:
        if args.command in ("build", "verify"):
            if args.command == "build":
                pack = build(load_config(args.config))
                write(pack, args.output)
            else:
                pack = verify(args.dataset)
            result = {
                "dataset_sha256": pack.sha256,
                "tasks": pack.manifest.task_count,
                "pairs": pack.manifest.pair_count,
                "review_status": pack.manifest.review_status,
                "status": "built" if args.command == "build" else "verified",
            }
        elif args.command == "replay":
            pack = verify(args.dataset)
            raw = _read(args.episode)
            json.loads(raw, object_pairs_hook=unique_json_keys)
            episode = Episode.model_validate_json(raw)
            case = next((case for case in pack.cases if case.task.task_id == episode.task_id), None)
            if case is None:
                raise PackError("The episode task does not belong to this dataset.")
            score = evaluate(case.spec, case.expected, episode)
            result = {
                "status": "verified" if score.valid else "blocked",
                "score": score.model_dump(),
            }
        else:
            if args.command == "qa":
                if args.output.resolve().is_relative_to(args.dataset.resolve()):
                    raise PackError("Choose a QA output directory outside the dataset tree.")
                summary = run_qa(verify(args.dataset), args.output)
            else:
                summary = verify_qa(args.dataset, args.qa)
            result = summary.model_dump(exclude={"artifacts"})
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    if result["status"] == "blocked":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
