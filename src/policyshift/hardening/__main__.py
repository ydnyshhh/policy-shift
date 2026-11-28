"""Run evaluation v2 locally against a verified dataset and saved evidence."""

from argparse import ArgumentParser
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

from policyshift.core import sha256_json
from policyshift.dataset import _json_line, _write_tree, verify_dataset
from policyshift.evaluation import Diagnostic
from policyshift.hardening.evaluator import HardenedEvaluation, evaluate
from policyshift.qa_models import source_revision
from policyshift.replay import ReplayError, load_reference_episode


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if any(output.is_relative_to(path.resolve()) for path in (args.dataset, args.run)):
        parser.error("Choose an output directory outside the input trees.")
    pack = verify_dataset(args.dataset)
    reports: dict[str, bytes] = {}
    valid = 0
    for spec in pack.specs:
        relative = (
            Path(spec.base.scenario) / spec.variant if len(pack.specs) > 3 else Path(spec.variant)
        )
        directory = args.run / relative
        try:
            report = evaluate(load_reference_episode(spec, directory))
        except ReplayError as exc:
            report = HardenedEvaluation(
                task_id=spec.task_id,
                terminal_reason="invalid_evidence",
                diagnostics=(Diagnostic(code=exc.code, message=str(exc)),),
            )
        reports[f"{relative.as_posix()}.json"] = _json_line(report.model_dump(mode="json"))
        valid += report.score_valid
    summary = {
        "dataset_sha256": pack.manifest_sha256,
        "evaluator_version": "policyshift-evaluator-2",
        "evaluator_source_sha256": sha256_json(
            {
                path.name: sha256(path.read_bytes()).hexdigest()
                for path in files(__package__).iterdir()
                if path.name.endswith((".py", ".json"))
            }
        ),
        "historical_source_sha256": source_revision(),
        "episodes": len(pack.specs),
        "score_valid": valid,
    }
    reports["summary.json"] = _json_line(summary)
    _write_tree(args.output, reports)
    print(reports["summary.json"].decode("utf-8").rstrip())
    if valid != len(pack.specs):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
