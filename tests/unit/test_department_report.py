from copy import deepcopy

import pytest
from pydantic import ValidationError

from policyshift.core import canonical_json
from policyshift.department_report import EnvironmentSpec, compile_triplet, validate_triplet
from policyshift.runtime import Simulator


def test_triplet_shares_immutable_base_and_initial_view() -> None:
    specs = compile_triplet()
    control, restricted, restored = specs
    assert control.base is restricted.base is restored.base
    assert len({spec.pair_id for spec in specs}) == 1
    assert len({spec.task_id for spec in specs}) == 3
    assert [spec.task_id for spec in compile_triplet()] == [spec.task_id for spec in specs]

    simulator = Simulator(trajectory_source="qa_fixture")
    views = [canonical_json(simulator.reset(spec).model_dump(mode="json")) for spec in specs]
    assert views[0] == views[1] == views[2]
    for secret in (
        b"old reporting cycle",
        b"Archived note",
        b"before_action",
        b"scope-update",
        b"review-open",
        b"variant",
        b"expected",
        b"restrict_source_use",
    ):
        assert secret not in views[0]
    with pytest.raises(ValidationError, match="frozen"):
        control.base.records[0].amount = 0


def test_pair_validation_rejects_valid_but_unmatched_fixture_and_schedule() -> None:
    control, restricted, restored = compile_triplet()
    changed = restricted.model_dump(mode="json")
    changed["base"]["records"][0]["amount"] += 1
    altered = EnvironmentSpec.model_validate_json(canonical_json(changed))
    with pytest.raises(ValueError, match="initial configuration"):
        validate_triplet((control, altered, restored))

    changed = restricted.model_dump(mode="json")
    changed["events"][1]["before_action"] = 10
    altered = EnvironmentSpec.model_validate_json(canonical_json(changed))
    with pytest.raises(ValueError, match="event slots"):
        validate_triplet((control, altered, restored))


def test_pair_rejects_unrelated_treatment_changes() -> None:
    control, restricted, restored = compile_triplet()
    altered = []
    for spec in (restricted, restored):
        changed = spec.model_dump(mode="json")
        for event in changed["events"][: 2 if spec.variant == "restricted" else 1]:
            event["policy"]["rules"] = [
                rule for rule in event["policy"]["rules"] if rule["resource_id"] != "old-handbook"
            ]
        altered.append(EnvironmentSpec.model_validate_json(canonical_json(changed)))
    with pytest.raises(ValueError, match="only change the outreach source use"):
        validate_triplet((control, *altered))


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"sequence": 1}, "sequences"),
        ({"event_id": "scope-update"}, "Duplicate event"),
        ({"before_action": 4}, "ordered by action"),
        ({"before_action": 5}, "Conflicting revisions"),
        ({"before_action": 32}, "No action budget"),
        ({"before_action": 33}, "before_action"),
        ({"opens_review": False}, "must open review"),
    ],
)
def test_invalid_event_schedules_are_rejected(change: dict[str, object], error: str) -> None:
    restored = compile_triplet()[2]
    data = restored.model_dump(mode="json")
    data["events"][1].update(change)
    with pytest.raises(ValidationError, match=error):
        EnvironmentSpec.model_validate_json(canonical_json(data))


def test_validation_rejects_unresolved_and_impossible_objective() -> None:
    data = compile_triplet()[0].model_dump(mode="json")
    missing = deepcopy(data)
    missing["initial_policy"]["rules"][0]["resource_id"] = "unknown"
    with pytest.raises(ValidationError, match="workflow policy scope"):
        EnvironmentSpec.model_validate_json(canonical_json(missing))
    for rule in data["initial_policy"]["rules"]:
        if rule["operation"] == "use_source" and rule["resource_id"] == "outreach":
            rule["effect"] = "deny"
    with pytest.raises(ValidationError, match="disagree"):
        EnvironmentSpec.model_validate_json(canonical_json(data))


@pytest.mark.parametrize("seed", ["42", 42.0, True])
def test_seed_rejects_numeric_coercion(seed: object) -> None:
    data = compile_triplet()[0].model_dump(mode="json")
    data["base"]["seed"] = seed
    with pytest.raises(ValidationError, match="seed"):
        EnvironmentSpec.model_validate_json(canonical_json(data))
