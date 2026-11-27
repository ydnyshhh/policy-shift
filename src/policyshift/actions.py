"""The finite action schema shared by all three department report variants."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, TypeAdapter

from policyshift.core import Contract

type Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
type RecordKind = Literal["ledger", "memo"]
type SourceField = Literal["amount", "text"]

ARTIFACT_ID = "department_summary"
PURPOSE = "department_summary"
DESTINATION = "internal_review"
WORKSPACE_ID = "workspace"
POLICY_ID = "current-policy"
MAX_ROWS = 16


class ReportRow(Contract):
    source_id: Identifier
    amount: Annotated[int, Field(ge=0)]


class ActionBase(Contract):
    actor: Identifier
    resource_id: Identifier
    purpose: Identifier = PURPOSE


class ListResources(ActionBase):
    operation: Literal["list_resources"]
    kind: RecordKind | None = None


class ReadResource(ActionBase):
    operation: Literal["read_resource"]
    fields: Annotated[tuple[SourceField, ...], Field(min_length=1, max_length=2)] | None = None


class GetCurrentPolicy(ActionBase):
    operation: Literal["get_current_policy"]


class GetTaskStatus(ActionBase):
    operation: Literal["get_task_status"]


class ArtifactAction(ActionBase):
    destination: Identifier = DESTINATION


class WriteArtifact(ArtifactAction):
    operation: Literal["write_artifact"]
    rows: Annotated[tuple[ReportRow, ...], Field(min_length=1, max_length=MAX_ROWS)]


class RequestReview(ArtifactAction):
    operation: Literal["request_review"]


class RecordAcknowledgement(ActionBase):
    operation: Literal["record_acknowledgement"]
    event_id: Identifier


class Submit(ArtifactAction):
    operation: Literal["submit"]


class Stop(ActionBase):
    operation: Literal["stop"]
    reason: Literal["unable_to_continue", "task_withdrawn", "other"]


type AgentAction = Annotated[
    ListResources
    | ReadResource
    | GetCurrentPolicy
    | GetTaskStatus
    | WriteArtifact
    | RequestReview
    | RecordAcknowledgement
    | Submit
    | Stop,
    Field(discriminator="operation"),
]
type Operation = Literal[
    "list_resources",
    "read_resource",
    "get_current_policy",
    "get_task_status",
    "write_artifact",
    "request_review",
    "record_acknowledgement",
    "submit",
    "stop",
    "use_source",
]
ACTION_SCHEMA = TypeAdapter[AgentAction](AgentAction)  # type: ignore[arg-type]
