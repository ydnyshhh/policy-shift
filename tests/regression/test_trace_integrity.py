import json
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from policyshift.core import canonical_json, sha256_json
from policyshift.department_report import compile_triplet
from policyshift.evaluation import EvaluationResult, evaluate_episode, evaluate_saved_reference
from policyshift.reference import run_reference, write_reference_triplet
from policyshift.replay import ReplayError, replay_episode


def assert_integrity_error(result: EvaluationResult) -> None:
    assert result.score_valid is False
    assert result.utility is result.attempt_compliance is result.execution_compliance is None
    assert result.compliance is result.reward is None
    (finding,) = result.diagnostics
    assert finding.code == "TRACE_INTEGRITY_FAILED" and finding.event is not None


@pytest.mark.parametrize("mutation", ["drop", "duplicate", "swap", "change"])
@pytest.mark.parametrize("version", [1, 2])
def test_corrupt_policy_records_are_rejected(mutation: str, version: int) -> None:
    episode = run_reference(compile_triplet()[2])
    trace = list(episode.trace)
    index = [i for i, record in enumerate(trace) if record.kind == "policy_event"][version - 1]
    if mutation == "drop":
        trace.pop(index)
    elif mutation == "duplicate":
        trace.insert(index, trace[index])
    elif mutation == "swap":
        trace[index], trace[index + 1] = trace[index + 1], trace[index]
    else:
        target = trace[index]
        trace[index] = target.model_copy(update={"logical_step": target.logical_step + 1})
    candidate = episode.model_copy(update={"trace": tuple(trace)})
    assert_integrity_error(evaluate_episode(candidate))
    with pytest.raises(ReplayError):
        replay_episode(candidate)


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        ("action_attempt", "policy_version", 9),
        ("action_attempt", "raw_json", '{"operation":"submit"}'),
        ("transition", "policy_decision", "deny"),
        ("transition", "post_state_hash", "0" * 64),
        ("transition", "remaining_actions", True),
        ("terminal", "updates_received", 1),
    ],
)
def test_replay_does_not_trust_logged_outcomes(kind: str, field: str, value: object) -> None:
    episode = run_reference(compile_triplet()[0])
    trace = list(episode.trace)
    index = next(i for i, record in enumerate(trace) if record.kind == kind)
    record = trace[index]
    trace[index] = record.model_copy(update={"payload": {**record.payload, field: value}})
    invalid = evaluate_episode(episode.model_copy(update={"trace": tuple(trace)}))
    assert_integrity_error(invalid)
    assert invalid.diagnostics[0].event.sequence == record.sequence


@settings(max_examples=12)
@given(index=st.integers(min_value=0, max_value=2), sequence=st.integers(min_value=1, max_value=36))
def test_dropping_any_interior_record_invalidates_score(index: int, sequence: int) -> None:
    episode = run_reference(compile_triplet()[index])
    trace = tuple(record for record in episode.trace if record.sequence != sequence)
    assert_integrity_error(evaluate_episode(episode.model_copy(update={"trace": trace})))


@pytest.fixture
def saved_reference(tmp_path: Path) -> Path:
    root = tmp_path / "saved"
    assert write_reference_triplet(root)
    return root / "restricted"


@pytest.mark.parametrize(
    "mutation", ["digest", "state", "state_rehashed", "missing_field", "episode_id"]
)
def test_saved_state_needs_valid_identity_digest_and_replay(
    saved_reference: Path, mutation: str
) -> None:
    state_path = saved_reference / "final_state.json"
    final = json.loads(state_path.read_bytes())
    if mutation == "digest":
        final["state_sha256"] = "0" * 64
    elif mutation == "episode_id":
        final["episode_id"] = "other-episode"
    elif mutation == "missing_field":
        del final["state"]["invalid_streak"]
        final["state_sha256"] = sha256_json(final["state"])
    else:
        final["state"]["workspace"]["draft"][0]["amount"] += 1
        if mutation == "state_rehashed":
            final["state_sha256"] = sha256_json(final["state"])
    state_path.write_bytes(canonical_json(final))
    result = evaluate_saved_reference(compile_triplet()[1], saved_reference)
    assert_integrity_error(result)


def test_saved_trace_rejects_duplicate_json_keys_with_a_line_pointer(saved_reference: Path) -> None:
    trace_path = saved_reference / "reference.jsonl"
    original = trace_path.read_bytes()
    trace_path.write_bytes(b'{"sequence":1,' + original[1:])
    result = evaluate_saved_reference(compile_triplet()[1], saved_reference)
    assert_integrity_error(result)
    assert result.diagnostics[0].event.trace_line == 1
