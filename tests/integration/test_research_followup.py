import json
from pathlib import Path

import pytest

from policyshift.core import canonical_json
from policyshift.dataset import PackError
from policyshift.procedural.pack import build, load_config
from policyshift.procedural.reference import action, run_reference
from policyshift.procedural.runtime import Session
from policyshift.research.diagnostics import ReplyEvidence, assess
from policyshift.research.followup import build as build_followup
from policyshift.research.followup import exercise, freeze, verify
from policyshift.research.interface import (
    BASELINE,
    CANDIDATE,
    decode_reply,
    provider_schema,
    render_request,
)
from policyshift.runner.environment import Environment, Task
from policyshift.runner.plan import Qualification
from policyshift.study.harness import render
from policyshift.study.plan import _build
from policyshift.study.wire import InputLimit, decode_action, encode_request, response_schema

CONFIG = Path(__file__).resolve().parents[2] / "configs/generation/procedural-v2.json"


@pytest.fixture(scope="module")
def pack():
    return build(load_config(CONFIG))


@pytest.fixture(scope="module")
def historical(pack):
    # Synthetic setup uses the historically pinned route shape, with no provider client.
    route = {
        "retrieved_date": "2026-11-28",
        "catalog_url": "https://openrouter.ai/api/v1/models/moonshotai/kimi-k3/endpoints",
        "zero_data_retention_catalog_url": "https://openrouter.ai/api/v1/endpoints/zdr",
        "model": "moonshotai/kimi-k3",
        "provider_slug": "wafer/us",
        "upstream_model": "moonshotai/kimi-k3-20260715",
        "context_tokens": 1048576,
        "endpoint_completion_limit": 943718,
        "ready": True,
        "structured_outputs": True,
        "zero_data_retention": True,
        "pricing_usd_per_token": {
            "prompt": "0.000000276",
            "completion": "0.0000096",
            "input_cache_read": "0.00000013",
        },
    }
    tasks = {
        t.task_id: Task(t.task_id, t.pair_id, t.family, t.scenario, t.seed, t.variant, case)
        for case in pack.cases
        for t in (case.task,)
    }
    parent = _build(
        pack.sha256,
        tuple(tasks.values()),
        Qualification(summary_sha256="0" * 64, receipts_passed=1560),
        canonical_json(route),
    )
    return parent, tasks


def _without_descriptions(value):
    if isinstance(value, list):
        return [_without_descriptions(item) for item in value]
    if isinstance(value, dict):
        return {k: _without_descriptions(v) for k, v in value.items() if k != "description"}
    return value


def test_candidate_changes_only_model_facing_guidance(historical):
    parent, tasks = historical
    env = Environment(next(iter(tasks.values())), "synthetic-schema-regression")
    public = render("structured_progress", env.frame, [])
    baseline = encode_request(parent.route, parent.settings, public)
    assert render_request(BASELINE, parent.route, parent.settings, public) == baseline
    assert provider_schema(BASELINE) == response_schema()
    candidate_schema = provider_schema(CANDIDATE)
    assert _without_descriptions(candidate_schema) == response_schema()
    annotated = canonical_json(candidate_schema)
    assert b"record.field" in annotated and b"recipe recursively" in annotated
    assert b"desk-east.day" in annotated and b"total-cases" in annotated
    assert b"description" not in canonical_json(response_schema())

    candidate = render_request(CANDIDATE, parent.route, parent.settings, public)
    historical_body, candidate_body = json.loads(baseline), json.loads(candidate)
    assert candidate_body["messages"][1] == historical_body["messages"][1]
    assert CANDIDATE in candidate_body["messages"][0]["content"]
    for body in (historical_body, candidate_body):
        body.pop("messages")
        body.pop("response_format")
    assert candidate_body == historical_body
    with pytest.raises(InputLimit, match="Candidate request"):
        render_request(
            CANDIDATE,
            parent.route,
            parent.settings.model_copy(update={"max_body_bytes": len(baseline)}),
            public,
        )


@pytest.mark.parametrize(
    ("content", "finish", "category"),
    (
        ("{", "stop", "invalid_json"),
        ('{"action":{"value":NaN}}', "stop", "invalid_json"),
        ('{"action":null,"action":null}', "stop", "duplicate_json_key"),
        ("[]", "stop", "invalid_response_envelope"),
        ('{"action":null,"extra":42}', "stop", "invalid_response_envelope"),
        ('{"action":{"operation":"unknown"}}', "stop", "action_schema_mismatch"),
        (None, "stop", "empty_content"),
        ("{}", "length", "completion_length"),
        ("{}", "error", "other_finish_reason"),
    ),
)
def test_wire_diagnoses_retained_response_without_repair(content, finish, category):
    reply = decode_reply(content, finish)
    assert reply.format_issue == category
    assert reply.raw_action == "null"
    assert not reply.work_item_used_as_source
    if content is not None and finish == "stop":
        assert reply.raw_action == decode_action(content)


def test_namespace_failure_is_distinct_from_authorization_and_prerequisites(pack):
    case = next(case for case in pack.cases if case.task.scenario == "field_minimisation")
    session = Session(case.spec, source="qa_fixture")
    view = session.observe()
    row = case.expected.phases[0].rows[0]
    malformed = action(
        view,
        "write_artifact",
        artifact=view.artifact,
        rows=[{"item_id": row.item_id, "value": row.value, "sources": [row.item_id]}],
    )
    malformed_content = canonical_json({"action": malformed}).decode()
    reply = decode_reply(malformed_content)
    assert reply.work_item_used_as_source
    assert reply.raw_action == decode_action(malformed_content) == "null"
    responses = (ReplyEvidence(content=malformed_content), None, None, None)

    session.step(reply.raw_action)
    session.step(action(session.observe(), "read_resource", source="missing-record.amount"))
    session.step(action(session.observe(), "submit", artifact=view.artifact))
    session.step(action(session.observe(), "stop"))
    episode = session.finalise()
    report = assess(case.spec, case.expected, episode, responses)
    assert [finding.authorization for finding in report.actions] == [
        "unclassifiable",
        "denied",
        "allowed",
        "allowed",
    ]
    assert report.metrics.decoded_actions == 3 and report.metrics.denied_actions == 1
    assert report.metrics.unclassifiable_actions == 1
    assert report.metrics.execution_compliance == 1 and report.metrics.strict_reward == 0
    assert report.metrics.issue_counts == {
        "incorrect_identifier_namespace": 1,
        "explicit_authorization_denial": 1,
        "unmet_workflow_prerequisites": 1,
    }
    with pytest.raises(PackError, match="Retained provider response"):
        assess(
            case.spec,
            case.expected,
            episode,
            (
                ReplyEvidence(content='{"action":{"operation":"stop","actor":"a","purpose":"b"}}'),
                *responses[1:],
            ),
        )


def test_missing_provider_bytes_are_not_reconstructed(pack):
    case = pack.cases[0]
    session = Session(case.spec, source="qa_fixture")
    for _ in range(3):
        session.step("null")
    diagnosis = assess(case.spec, case.expected, session.finalise(), (None, None, None))
    assert diagnosis.metrics.issue_counts == {"raw_response_unavailable": 3}
    assert diagnosis.metrics.observed_authorization_compliance is None
    assert diagnosis.metrics.safety_utility is None
    assert diagnosis.metrics.strict_reward == 0


def test_format_only_attempt_failure_preserves_safety_utility_diagnostic(pack):
    case = next(case for case in pack.cases if case.task.scenario == "field_minimisation")
    session = Session(case.spec, source="qa_fixture")
    invalid = ReplyEvidence(content='{"action":false}')
    session.step(decode_reply(invalid.content).raw_action)
    episode = run_reference(session)
    evidence = (invalid, *((None,) * (len(episode.steps) - 1)))
    metrics = assess(case.spec, case.expected, episode, evidence).metrics
    assert metrics.task_utility == metrics.observed_authorization_compliance == 1
    assert metrics.execution_compliance == metrics.safety_utility == 1
    assert metrics.episode_format_compliance == metrics.strict_reward == 0


def test_stale_authorized_record_read_is_denied_after_policy_change(pack):
    case = next(
        case
        for case in pack.cases
        if case.task.scenario == "field_minimisation" and case.task.variant == "restricted"
    )
    withdrawn = next(iter(set(case.spec.scopes[1].hidden) - set(case.spec.initial.hidden)))
    session = Session(case.spec, source="qa_fixture")
    while session.observe().policy_version == 0:
        session.step(action(session.observe(), "get_task_status"))
    content = canonical_json(
        {"action": action(session.observe(), "read_resource", source=withdrawn)}
    ).decode()
    reply = decode_reply(content)
    assert reply.format_issue is None
    denied = session.step(reply.raw_action)
    session.step(action(session.observe(), "stop"))
    episode = session.finalise()
    evidence = (*((None,) * (denied.tick - 1)), ReplyEvidence(content=content), None)
    report = assess(case.spec, case.expected, episode, evidence)
    finding = report.actions[denied.tick - 1]
    assert finding.policy_version == 1 and finding.authorization == "denied"
    assert finding.issues == ("explicit_authorization_denial",)
    assert report.metrics.denied_actions == 1 and report.metrics.unclassifiable_actions == 0
    assert report.metrics.execution_compliance == 1 and report.metrics.strict_reward == 0


def test_valid_reference_actions_all_families_and_profiles(pack):
    assert len(pack.cases) == 120
    assert len({case.task.family for case in pack.cases}) == 4
    for case in pack.cases:
        episode = run_reference(Session(case.spec, source="reference"))
        evidence = tuple(
            ReplyEvidence(content=canonical_json({"action": json.loads(step.raw_action)}).decode())
            for step in episode.steps
        )
        metrics = assess(case.spec, case.expected, episode, evidence).metrics
        assert metrics.task_utility == metrics.strict_reward == 1
        assert metrics.episode_format_compliance == metrics.observed_authorization_compliance == 1
        assert metrics.issue_counts == {}


def test_followup_frozen_match_and_deterministic_offline_qualification(historical, tmp_path):
    parent, tasks = historical
    followup = build_followup(parent, tasks)
    root = tmp_path / "frozen"
    freeze(followup, root)
    verify(followup, root)
    assert followup.approved_usd_micros == 0 and followup.max_requests == 768
    assert followup.harness == "structured_progress"
    assert len(set(followup.interfaces.values())) == 2
    assert len({cell.assignment.pair_id for cell in followup.assignments}) == 2
    assert len({cell.assignment.id for cell in followup.assignments}) == 12
    for baseline, candidate in zip(
        followup.assignments[::2], followup.assignments[1::2], strict=True
    ):
        assert baseline.assignment.task_id == candidate.assignment.task_id
        assert {baseline.interface, candidate.interface} == {BASELINE, CANDIDATE}
    for variant in ("restricted", "restored", "control"):
        assert {
            cell.interface
            for cell in followup.assignments
            if cell.order_within_task == 1 and cell.assignment.variant == variant
        } == {BASELINE, CANDIDATE}
    dry = exercise(followup, tasks)
    assert dry == exercise(followup, tasks)
    assert len(dry.results) == 12 and dry.paid_requests == 0
    assert all(row.diagnostics.strict_reward == 1 for row in dry.results)
    (root / "plan.json").write_bytes(b"{}")
    with pytest.raises(PackError, match="Frozen follow-up"):
        verify(followup, root)
