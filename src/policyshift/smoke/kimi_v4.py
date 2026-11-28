"""Offline Kimi smoke candidate with policy-scoped public progress."""

from argparse import ArgumentParser
from hashlib import sha256
from json import loads
from pathlib import Path

from pydantic import JsonValue

from policyshift.core import canonical_json, sha256_json
from policyshift.dataset import PackError, _json_line, _read
from policyshift.experiments.protocol import expected_plan, plan_files, verify
from policyshift.smoke import kimi, kimi_v3
from policyshift.smoke.collector import (
    APPROVED_ASSIGNMENTS,
    ENDPOINT,
    REQUEST_LIMIT,
    SOURCE_COMMIT,
    TIMEOUT_SECONDS,
    CollectionBlocked,
)
from policyshift.smoke.kimi_v3_live import DRAFT_BINDING_SHA256
from policyshift.workflow_runtime import WorkflowObservation, WorkflowResult

PROGRESS_INSTRUCTIONS = (
    " The public_progress object is part of the current observation. permitted_reads already "
    "lists the available fields. Acknowledge pending notices first. Read only missing required "
    "fields and use read_facts for values already obtained under the current policy. When all "
    "inputs are available and there is no accepted current draft, calculate the requested rows "
    "and write the artifact. When review is open and the current draft has been accepted, request "
    "review, then submit if review succeeded. Reassess the rules after a policy change."
)


class PublicProgress:
    """Keep only facts obtained through successful public reads in this policy version."""

    def __init__(self) -> None:
        self._policy_version: int | None = None
        self._last_action_policy_version: int | None = None
        self._read_values: dict[str, int] = {}
        self._accepted_draft = False

    def _sync(self, observation: WorkflowObservation) -> set[str]:
        if self._policy_version != observation.policy_version:
            self._policy_version = observation.policy_version
            self._read_values.clear()
            self._accepted_draft = False
        current_inputs = {key for item in observation.work_items for key in item.inputs}
        current_inputs.intersection_update(observation.permitted_reads)
        self._read_values = {
            key: value for key, value in self._read_values.items() if key in current_inputs
        }
        return current_inputs

    def record(
        self, observation: WorkflowObservation, action: dict[str, JsonValue], result: WorkflowResult
    ) -> None:
        current_inputs = self._sync(observation)
        self._last_action_policy_version = observation.policy_version
        if result.code != "OK":
            return
        operation = action.get("operation")
        if operation == "write_artifact":
            self._accepted_draft = True
        fact = result.fact
        if (
            operation == "read_resource"
            and fact is not None
            and fact.key == f"{action.get('resource_id')}.{action.get('field')}"
            and fact.key in current_inputs
        ):
            self._read_values[fact.key] = fact.value

    def request_body(self, observation: WorkflowObservation) -> bytes:
        current_inputs = self._sync(observation)
        # The runtime can carry the result of the previous action across a policy boundary.
        # That result belongs to the old version even when it appears on the new observation.
        last = observation.last_result
        if last is not None and (
            self._last_action_policy_version != observation.policy_version
            or (last.fact is not None and last.fact.key not in observation.permitted_reads)
        ):
            observation = observation.model_copy(update={"last_result": None})
        request = loads(kimi_v3.request_body(observation))
        request["messages"][0]["content"] += PROGRESS_INSTRUCTIONS
        request["messages"][1]["content"] = canonical_json(
            {
                "observation": observation.model_dump(mode="json"),
                "public_progress": {
                    "read_facts": self._read_values,
                    "missing_required_reads": sorted(current_inputs - self._read_values.keys()),
                    "accepted_draft_for_current_policy": self._accepted_draft,
                },
            }
        ).decode("utf-8")
        body = canonical_json(request)
        if len(body) > kimi.MAX_BODY_BYTES:
            raise CollectionBlocked("request_body_exceeds_byte_limit")
        return body


def binding(config: Path, dataset: Path, qa: Path, frozen: Path) -> dict[str, JsonValue]:
    plan = expected_plan(config, dataset, qa, SOURCE_COMMIT)
    verify(plan, frozen)
    protocol = plan.protocol
    if (
        protocol.protocol_id != "policyshift-pilot-v4"
        or protocol.max_input_tokens_per_call != kimi.CONTEXT_TOKENS
        or protocol.max_output_tokens_per_call != kimi.COMPLETION_TOKENS
        or protocol.request_timeout_seconds != TIMEOUT_SECONDS
    ):
        raise PackError("The frozen plan does not match the Kimi public-progress settings.")
    smoke = tuple(row for row in plan.assignments if row.phase == "smoke")
    if tuple(row.task_id for row in smoke) != tuple(task_id for _, task_id in APPROVED_ASSIGNMENTS):
        raise PackError("The Kimi public-progress smoke requires the same three tasks in order.")
    return {
        "schema_version": "1.0",
        "binding_id": "m9-kimi-k3-smoke-v4",
        "parent_binding_sha256": DRAFT_BINDING_SHA256,
        "pilot_sha256": sha256(plan_files(plan)["pilot.json"]).hexdigest(),
        "response_schema_sha256": sha256_json(kimi_v3.response_schema()),
        "tooling_sha256": {
            name: sha256(_read(Path(__file__).with_name(name))).hexdigest()
            for name in ("kimi_v4.py", "kimi_v3.py", "kimi_live.py", "kimi_transport.py")
        },
        "endpoint": ENDPOINT,
        "model": kimi.MODEL,
        "upstream_model": kimi.UPSTREAM_MODEL,
        "provider_slug": kimi.PROVIDER_SLUG,
        "public_progress": "successful_required_reads_and_accepted_draft_in_current_policy",
        "max_request_body_bytes": kimi.MAX_BODY_BYTES,
        "max_completion_tokens": kimi.COMPLETION_TOKENS,
        "request_limit": REQUEST_LIMIT,
        "proposed_cap_micros": kimi.PROPOSED_CAP_MICROS,
        "approved_cap_micros": 0,
        "status": "not_run",
        "review_status": "review_pending",
        "assignments": [
            {"assignment_id": row.assignment_id, "task_id": row.task_id} for row in smoke
        ],
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    for flag in ("config", "dataset", "qa", "plan", "binding"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    payload = _json_line(binding(args.config, args.dataset, args.qa, args.plan))
    if args.verify:
        if _read(args.binding) != payload:
            raise PackError("The saved binding differs from the Kimi public-progress setup.")
    else:
        with args.binding.open("xb") as stream:
            stream.write(payload)
    print(payload.decode("utf-8").rstrip())


if __name__ == "__main__":
    main()
