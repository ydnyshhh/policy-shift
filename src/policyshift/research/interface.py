"""Prospective M14.2 action guidance with the unchanged procedural parser."""

import json
from copy import deepcopy
from typing import Literal

from pydantic import JsonValue, TypeAdapter, ValidationError
from pydantic_core import ErrorDetails

from policyshift.actions import Identifier
from policyshift.core import Contract, canonical_json, unique_json_keys
from policyshift.procedural.runtime import ACTIONS
from policyshift.study.harness import Input
from policyshift.study.plan import Route, Settings
from policyshift.study.wire import InputLimit, encode_request, response_schema
from policyshift.workflow import SourceKey

BASELINE: Literal["m14-v1"] = "m14-v1"
CANDIDATE: Literal["m14.2-provenance-v1"] = "m14.2-provenance-v1"
type InterfaceVersion = Literal["m14-v1", "m14.2-provenance-v1"]
type FormatIssue = Literal[
    "completion_length",
    "other_finish_reason",
    "empty_content",
    "invalid_json",
    "duplicate_json_key",
    "invalid_response_envelope",
    "action_schema_mismatch",
    "incorrect_identifier_namespace",
]

PROVENANCE_GUIDE = (
    "A work-item ID names a requested output. A record-source key names a record field "
    "(record.field) and comes from the current resources. For each draft row, use the "
    "current work-item ID in item_id and the calculated integer in value. In sources, "
    "include each underlying record-source key once. If a recipe input names another "
    "work item, follow its recipe recursively to the original record fields. "
    "For example, if item total-cases uses item east-count and record desk-west.day, "
    "and east-count uses desk-east.day, total-cases has sources "
    '["desk-east.day", "desk-west.day"]. This example is illustrative.'
)

_ITEM_ID = TypeAdapter[Identifier](Identifier.__value__)
_SOURCE_KEY = TypeAdapter[SourceKey](SourceKey.__value__)


class DecodedReply(Contract):
    raw_action: str
    format_issue: FormatIssue | None = None
    work_item_used_as_source: bool = False


def provider_schema(version: InterfaceVersion) -> dict[str, JsonValue]:
    schema = deepcopy(response_schema())
    if version == BASELINE:
        return schema
    properties = schema["properties"]
    assert isinstance(properties, dict)
    action = properties["action"]
    assert isinstance(action, dict)
    branches = action["anyOf"]
    assert isinstance(branches, list)
    for branch in branches:
        assert isinstance(branch, dict)
        fields = branch["properties"]
        assert isinstance(fields, dict)
        if isinstance(source := fields.get("source"), dict):
            source["description"] = "A record-source key from the current resources, record.field."
        if isinstance(rows := fields.get("rows"), dict):
            rows["description"] = PROVENANCE_GUIDE
            row = rows["items"]
            assert isinstance(row, dict)
            row_fields = row["properties"]
            assert isinstance(row_fields, dict)
            for name, description in {
                "item_id": (
                    "The ID of the current work item this row completes, such as total-cases."
                ),
                "value": "The integer result of the current work-item recipe.",
                "sources": (
                    "Unique original record-source keys (record.field) for the full recipe, "
                    "including keys reached through nested work items."
                ),
            }.items():
                field = row_fields[name]
                assert isinstance(field, dict)
                field["description"] = description
    return schema


def render_request(
    version: InterfaceVersion, route: Route, settings: Settings, payload: Input
) -> bytes:
    old = encode_request(route, settings, payload)
    if version == BASELINE:
        return old
    body = json.loads(old)
    body["messages"][0]["content"] += f" Action interface {CANDIDATE}. {PROVENANCE_GUIDE}"
    contract = body["response_format"]["json_schema"]
    contract["name"] = "procedural_action_provenance_v1"
    contract["schema"] = provider_schema(version)
    result = canonical_json(body)
    if len(result) > settings.max_body_bytes:
        raise InputLimit("Candidate request exceeds the frozen byte-admission limit.")
    return result


def _namespace_error(issue: ErrorDetails) -> bool:
    if issue["type"] != "string_pattern_mismatch" or not isinstance(issue["input"], str):
        return False
    location = issue["loc"]
    if location == ("read_resource", "source") or (
        location[:2] == ("write_artifact", "rows") and location[-2:-1] == ("sources",)
    ):
        other = _ITEM_ID
    elif location[:2] == ("write_artifact", "rows") and location[-1:] == ("item_id",):
        other = _SOURCE_KEY
    else:
        return False
    try:
        other.validate_python(issue["input"])
    except ValidationError:
        return False
    return True


def _is_row_id_source(action: object, issue: ErrorDetails) -> bool:
    if (
        not isinstance(action, dict)
        or issue["loc"][:2] != ("write_artifact", "rows")
        or issue["loc"][-2:-1] != ("sources",)
    ):
        return False
    rows = action.get("rows")
    return isinstance(rows, list) and any(
        isinstance(row, dict) and row.get("item_id") == issue["input"] for row in rows
    )


def _reject_constant(value: str) -> None:
    raise json.JSONDecodeError(f"Non-JSON number {value}", value, 0)


def _malformed(issue: FormatIssue, *, row_id: bool = False) -> DecodedReply:
    return DecodedReply(raw_action="null", format_issue=issue, work_item_used_as_source=row_id)


def decode_reply(content: str | None, finish_reason: str | None = "stop") -> DecodedReply:
    """Keep the raw failure category and pass a rejected response through as a failed action."""
    if finish_reason == "length":
        return _malformed("completion_length")
    if finish_reason != "stop":
        return _malformed("other_finish_reason")
    if not content or not content.strip():
        return _malformed("empty_content")
    try:
        envelope = json.loads(
            content, object_pairs_hook=unique_json_keys, parse_constant=_reject_constant
        )
    except (json.JSONDecodeError, RecursionError):
        return _malformed("invalid_json")
    except ValueError:
        return _malformed("duplicate_json_key")
    if not isinstance(envelope, dict) or set(envelope) != {"action"}:
        return _malformed("invalid_response_envelope")
    action = envelope["action"]
    try:
        raw = canonical_json(action)
        ACTIONS.validate_json(raw)
    except ValidationError as exc:
        namespace = tuple(
            issue
            for issue in exc.errors(include_url=False, include_context=False)
            if _namespace_error(issue)
        )
        if namespace:
            return _malformed(
                "incorrect_identifier_namespace",
                row_id=any(_is_row_id_source(action, issue) for issue in namespace),
            )
        return _malformed("action_schema_mismatch")
    except (ValueError, TypeError, RecursionError):
        return _malformed("action_schema_mismatch")
    return DecodedReply(raw_action=raw.decode())
