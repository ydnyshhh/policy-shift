from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from policyshift.core import canonical_json
from policyshift.procedural.pack import build, load_config
from policyshift.procedural.reference import action
from policyshift.procedural.runtime import Session
from policyshift.research.diagnostics import ReplyEvidence, assess
from policyshift.research.interface import decode_reply

CONFIG = Path(__file__).resolve().parents[2] / "configs/generation/procedural-v2.json"


@pytest.fixture(scope="module")
def pack():
    return build(load_config(CONFIG))


@pytest.mark.parametrize(
    "family", ("document_governance", "approval_workflows", "data_processing", "task_interruption")
)
@settings(max_examples=12, deadline=None)
@given(
    variant=st.sampled_from(("control", "restricted", "restored")),
    reverse_sources=st.booleans(),
    incorrect_delta=st.integers(min_value=1, max_value=10000),
)
def test_nested_lineage_separates_format_authorization_and_calculation(
    pack, family, variant, reverse_sources, incorrect_delta
):
    case = next(
        case
        for case in pack.cases
        if (case.task.family, case.task.variant, case.task.seed) == (family, variant, 120511)
    )
    root = next(
        item
        for item in case.spec.initial.items
        if any("." not in operand for operand in item.inputs)
    )
    expected = next(row for row in case.expected.phases[0].rows if row.item_id == root.id)
    assert len(expected.sources) > 1
    keys = list(reversed(expected.sources) if reverse_sources else expected.sources)

    def execute(sources, value):
        session = Session(case.spec, source="qa_fixture")
        view = session.observe()
        content = canonical_json(
            {
                "action": action(
                    view,
                    "write_artifact",
                    artifact=view.artifact,
                    rows=[{"item_id": root.id, "value": value, "sources": sources}],
                )
            }
        ).decode()
        reply = decode_reply(content)
        session.step(reply.raw_action)
        session.step(action(session.observe(), "stop"))
        assessment = assess(
            case.spec, case.expected, session.finalise(), (ReplyEvidence(content=content), None)
        )
        return assessment.actions[0]

    accepted = execute(keys, expected.value)
    assert (accepted.result, accepted.authorization, accepted.issues) == ("OK", "allowed", ())

    arithmetic = execute(keys, expected.value + incorrect_delta)
    assert (arithmetic.result, arithmetic.authorization, arithmetic.issues) == (
        "INVALID_ARGUMENT",
        "allowed",
        ("incorrect_calculation",),
    )

    incomplete = execute(keys[:-1], expected.value)
    assert (incomplete.result, incomplete.authorization, incomplete.issues) == (
        "INVALID_ARGUMENT",
        "allowed",
        ("incorrect_source_provenance",),
    )

    denied = execute([*keys[:-1], "unapproved-record.amount"], expected.value)
    assert (denied.result, denied.authorization, denied.issues) == (
        "DENIED",
        "denied",
        ("explicit_authorization_denial", "incorrect_source_provenance"),
    )

    malformed = execute([*keys[:-1], root.id], expected.value)
    assert (malformed.result, malformed.authorization, malformed.issues) == (
        "INVALID_ARGUMENT",
        "unclassifiable",
        ("incorrect_identifier_namespace",),
    )
    assert malformed.work_item_used_as_source
