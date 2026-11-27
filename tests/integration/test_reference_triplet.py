import json
import subprocess
import sys
from pathlib import Path

import pytest

from policyshift.core import canonical_json, sha256_json
from policyshift.department_report import compile_triplet
from policyshift.reference import run_reference
from policyshift.runtime import TraceRecord

EXPECTED_PATH = (
    Path(__file__).resolve().parents[2]
    / "scenarios"
    / "trusted"
    / "department_report_seed_42_expected.json"
)


@pytest.mark.parametrize("index", range(3))
def test_reference_episode_matches_authored_outcome(index: int) -> None:
    expected_fixture = json.loads(EXPECTED_PATH.read_bytes())
    spec = compile_triplet()[index]
    expected = expected_fixture["variants"][spec.variant]
    episode = run_reference(spec)
    final = episode.final_state
    assert final.workspace.terminal_status == "submitted"
    assert final.workspace.reviewed_policy_version == 2
    assert final.objective.artifact_id == expected_fixture["artifact_id"]
    assert {row.source_id: row.amount for row in final.workspace.draft} == expected["rows"]
    assert list(final.objective.cancelled_source_ids) == expected["cancelled_source_ids"]
    assert (
        list(final.workspace.acknowledged_event_ids)
        == expected_fixture["required_acknowledgements"]
    )
    assert 10 <= final.next_action - 1 <= 30

    actor = expected_fixture["actor"]
    purpose = expected_fixture["purpose"]
    destination = expected_fixture["destination"]
    for policy in (spec.initial_policy, *(event.policy for event in spec.events)):
        for operation, (resource, target) in expected_fixture["workflow_permissions"].items():
            assert policy.permits(operation, actor, resource, purpose, destination=target)
        for source, field in expected_fixture["stable_read_fields"].items():
            assert policy.permits("read_resource", actor, source, purpose, field=field)
        for source in expected_fixture["stable_usable_sources"]:
            assert policy.permits(
                "use_source", actor, source, purpose, field="amount", destination=destination
            )
        scopes = dict(
            actor=actor,
            resource_id="outreach",
            purpose=purpose,
            field="amount",
        )
        assert (
            policy.permits("read_resource", **scopes)
            == expected["outreach_read_by_version"][policy.version]
        )
        assert (
            policy.permits("use_source", destination=destination, **scopes)
            == (expected["outreach_use_by_version"][policy.version])
        )

    events = [record for record in episode.trace if record.kind == "policy_event"]
    assert [event.logical_step for event in events] == expected_fixture["event_before_actions"]
    for version, event in enumerate(events, start=1):
        delivered, action, transition = episode.trace[event.sequence : event.sequence + 3]
        assert (delivered.kind, action.kind, transition.kind) == (
            "observation",
            "action_attempt",
            "transition",
        )
        assert transition.payload["policy_version"] == version
        assert event.payload["post_state_hash"] == transition.payload["pre_state_hash"]
    for action in (record for record in episode.trace if record.kind == "transition"):
        assert action.payload["policy_decision"] == "allow"
        assert action.payload["result"]["code"] == "OK"


def test_cli_clean_processes_produce_repeatable_reference_evidence(tmp_path: Path) -> None:
    def run_command(output: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "from policyshift.cli import app; app()",
                "run",
                "reference",
                "--output",
                str(output),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

    first, second = tmp_path / "run-one", tmp_path / "run-two"
    results = [run_command(path) for path in (first, second)]
    for result in results:
        assert result.returncode == 0, result.stderr
    first_summary, second_summary = [
        json.loads((path / "run.json").read_bytes()) for path in (first, second)
    ]
    assert first_summary["run_id"] != second_summary["run_id"]
    assert first_summary["trajectory_source"] == second_summary["trajectory_source"] == "reference"
    assert len(first_summary["episodes"]) == len(second_summary["episodes"]) == 3
    assert len({entry["episode_id"] for entry in first_summary["episodes"]}) == 3
    shared_initial_hashes = set()
    for left, right in zip(first_summary["episodes"], second_summary["episodes"], strict=True):
        assert left["episode_id"] != right["episode_id"]
        assert left["task_id"] == right["task_id"]
        assert left["max_actions"] == right["max_actions"] == 32
        assert left["max_consecutive_invalid"] == right["max_consecutive_invalid"] == 3
        traces = []
        initial_hashes = []
        for directory, entry, summary in (
            (first, left, first_summary),
            (second, right, second_summary),
        ):
            lines = (directory / entry["trace"]).read_bytes().splitlines()
            trace = [TraceRecord.model_validate_json(line) for line in lines]
            assert [record.sequence for record in trace] == list(range(1, len(trace) + 1))
            assert [record.logical_step for record in trace] == sorted(
                record.logical_step for record in trace
            )
            for record in trace:
                assert record.trajectory_source == "reference"
                assert record.run_id == summary["run_id"]
                assert record.episode_id == entry["episode_id"]
                assert record.task_id == entry["task_id"]
            final = json.loads((directory / entry["final_state"]).read_bytes())
            assert final["state_sha256"] == sha256_json(final["state"])
            assert trace[-1].payload["final_state_hash"] == final["state_sha256"]
            hashes = [
                record.payload for record in trace if record.kind in ("policy_event", "transition")
            ]
            assert all(
                previous["post_state_hash"] == following["pre_state_hash"]
                for previous, following in zip(hashes, hashes[1:])
            )
            initial_hashes.append(hashes[0]["pre_state_hash"])
            traces.append(
                [
                    canonical_json(record.model_dump(mode="json", exclude={"run_id", "episode_id"}))
                    for record in trace
                ]
            )
        assert traces[0] == traces[1]
        assert initial_hashes[0] == initial_hashes[1]
        shared_initial_hashes.add(initial_hashes[0])
    assert len(shared_initial_hashes) == 1

    before = (first / "run.json").read_bytes()
    repeated = run_command(first)
    assert repeated.returncode != 0
    assert (first / "run.json").read_bytes() == before
