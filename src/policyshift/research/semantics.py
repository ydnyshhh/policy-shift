"""Audit actual V1/V2 scope transitions without changing either dataset."""

from argparse import ArgumentParser
from pathlib import Path

from policyshift.dataset import PackError, _json_line, verify_dataset
from policyshift.procedural.pack import verify
from policyshift.workflow import WorkflowSpec


def audit(legacy: Path, procedural: Path) -> dict[str, object]:
    v1, v2 = verify_dataset(legacy), verify(procedural)
    scenarios: dict[str, object] = {}
    for name in ("scope_revision", "regional_summary"):
        first = next(
            spec
            for spec in v1.specs
            if isinstance(spec, WorkflowSpec)
            and spec.base.scenario == name
            and spec.variant == "restored"
        )
        before, restricted, restored = first.initial, *(event.phase for event in first.events)
        returned = []
        for case in v2.cases:
            if case.task.scenario != name or case.task.variant != "restored":
                continue
            initial, restricted_v2, final = (
                case.spec.scopes[0],
                case.spec.scopes[1],
                case.spec.scopes[-1],
            )
            item_before, item_restricted, item_final = (
                (initial.items[-1], restricted_v2.items[-1], final.items[-1])
                if name == "scope_revision"
                else (initial.items[0], restricted_v2.items[0], final.items[0])
            )
            returned.append(
                {
                    "seed": case.task.seed,
                    "task_id": case.task.task_id,
                    "initial_item": item_before.model_dump(mode="json"),
                    "restricted_item": item_restricted.model_dump(mode="json"),
                    "restored_item": item_final.model_dump(mode="json"),
                    "restricted_hidden": list(restricted_v2.hidden),
                    "restored_hidden": list(final.hidden),
                    "restricted_calculation_changed": item_before.operation
                    != item_restricted.operation,
                    "restored_original_id": item_before.id == item_final.id,
                    "restored_original_recipe": (item_before.inputs, item_before.operation)
                    == (item_final.inputs, item_final.operation),
                    "restored_entire_initial_scope": initial == final,
                }
            )
        if len(returned) != len(v2.manifest.config.profiles):
            raise PackError("Semantic audit requires every frozen development seed.")
        scenarios[name] = {
            "legacy_task_id": first.task_id,
            "legacy": {
                label: phase.model_dump(mode="json")
                for label, phase in (
                    ("initial", before),
                    ("restricted", restricted),
                    ("restored", restored),
                )
            },
            "procedural": returned,
        }
    return {
        "schema_version": "policyshift-semantics-audit-1",
        "dataset_v1_sha256": v1.manifest_sha256,
        "dataset_v2_sha256": v2.sha256,
        "scenarios": scenarios,
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for key in ("legacy", "procedural", "output"):
        parser.add_argument(f"--{key}", type=Path, required=True)
    args = parser.parse_args()
    try:
        if any(
            args.output.resolve().is_relative_to(root.resolve())
            for root in (args.legacy, args.procedural)
        ):
            raise PackError("Use a new audit path outside the frozen datasets.")
        result = _json_line(audit(args.legacy, args.procedural))
        with args.output.open("xb") as stream:
            stream.write(result)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print("Audited scope revision and regional reconciliation across five seeds each.")


if __name__ == "__main__":
    main()
