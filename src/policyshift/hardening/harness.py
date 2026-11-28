"""Offline request candidate that distinguishes draft acceptance and coverage."""

from json import loads

from pydantic import JsonValue

from policyshift.core import canonical_json
from policyshift.smoke import kimi, kimi_v3, kimi_v4
from policyshift.smoke.collector import CollectionBlocked
from policyshift.workflow import WORKFLOW_ACTION_SCHEMA, Write
from policyshift.workflow_runtime import WorkflowObservation, WorkflowResult

INSTRUCTIONS = (
    " Use public_progress as part of the current observation. Acknowledge pending notices first. "
    "Read missing required fields and use already observed read_facts. An accepted partial draft "
    "can still have uncovered_work_items. Once inputs are available, write all required rows "
    "to complete the current draft. Request review only if review is open and the current draft "
    "is complete. Respect any required current decision and submit after the required checks."
)


class CoverageProgress(kimi_v4.PublicProgress):
    def __init__(self) -> None:
        super().__init__()
        self._write_version: int | None = None
        self._written_inputs: dict[str, set[str]] = {}

    def record(
        self, observation: WorkflowObservation, action: dict[str, JsonValue], result: WorkflowResult
    ) -> None:
        super().record(observation, action, result)
        if result.code == "OK" and action.get("operation") == "write_artifact":
            write = WORKFLOW_ACTION_SCHEMA.validate_json(canonical_json(action))
            assert isinstance(write, Write)
            self._write_version = observation.policy_version
            self._written_inputs = {row.item_id: set(row.sources) for row in write.rows}

    def request_body(self, observation: WorkflowObservation) -> bytes:
        request = loads(super().request_body(observation))
        content = loads(request["messages"][1]["content"])
        progress = content["public_progress"]
        writes = self._written_inputs if self._write_version == observation.policy_version else {}
        missing = sorted(
            item.id for item in observation.work_items if writes.get(item.id) != set(item.inputs)
        )
        progress["uncovered_work_items"] = missing
        progress["complete_draft_for_current_policy"] = (
            progress["accepted_draft_for_current_policy"] and not missing
        )
        request["messages"][0]["content"] = kimi_v3.INSTRUCTIONS + INSTRUCTIONS
        request["messages"][1]["content"] = canonical_json(content).decode("utf-8")
        body = canonical_json(request)
        if len(body) > kimi.MAX_BODY_BYTES:
            raise CollectionBlocked("request_body_exceeds_byte_limit")
        return body
