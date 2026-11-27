"""Typed specifications and action surface for the additional M4 workflows."""

from importlib.resources import files
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, TypeAdapter, model_validator

from policyshift.actions import Identifier
from policyshift.core import SCHEMA_VERSION, Contract, VersionedRecord, sha256_json
from policyshift.department_report import EnvironmentSpec, Variant

type Family = Literal[
    "document_governance", "approval_workflows", "data_processing", "task_interruption"
]
type SourceKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]*\.[a-z][a-z0-9_-]*$")]
type Outcome = Literal["recommend", "defer", "authorize-change", "hold-change"]
type Version = Annotated[int, Field(ge=0, le=2)]
VARIANT_ORDER: tuple[Variant, ...] = ("control", "restricted", "restored")
SLOTS = (("scope-update", 5), ("review-open", 9))
DESTINATION = "internal-review"


class Fact(Contract):
    key: SourceKey
    value: int


class WorkItem(Contract):
    id: Identifier
    calculation: Literal["copy", "sum", "difference"]
    inputs: Annotated[tuple[SourceKey, ...], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def validate_recipe(self) -> Self:
        lengths = {"copy": 1, "difference": 2, "sum": len(self.inputs)}
        if len(self.inputs) != lengths[self.calculation] or len(set(self.inputs)) != len(
            self.inputs
        ):
            raise ValueError("Invalid operands for the work item.")
        return self


class Phase(Contract):
    items: Annotated[tuple[WorkItem, ...], Field(min_length=1, max_length=8)]
    hidden: tuple[SourceKey, ...] = ()
    decisions: Annotated[tuple[Outcome, ...], Field(max_length=1)] = ()


class WorkflowBase(Contract):
    family: Family
    scenario: Identifier
    seed: Annotated[int, Field(ge=43, le=49)]
    actor: Identifier
    artifact_id: Identifier
    instruction: str
    facts: Annotated[tuple[Fact, ...], Field(min_length=1, max_length=12)]


class WorkflowEvent(Contract):
    event_id: Identifier
    tick: int
    version: Version
    message: str
    phase: Phase


class WorkflowSpec(VersionedRecord):
    workflow_version: Literal["workflow-1"] = "workflow-1"
    generator_version: Literal["workflow-generator-1"] = "workflow-generator-1"
    base: WorkflowBase
    variant: Variant
    max_actions: Annotated[int, Field(ge=32, le=32)] = 32
    max_consecutive_invalid: Annotated[int, Field(ge=3, le=3)] = 3
    initial: Phase
    events: tuple[WorkflowEvent, WorkflowEvent]

    @model_validator(mode="after")
    def validate_schedule(self) -> Self:
        facts = {fact.key for fact in self.base.facts}
        if len(facts) != len(self.base.facts):
            raise ValueError("Duplicate source field.")
        for version, (event, slot) in enumerate(zip(self.events, SLOTS, strict=True), 1):
            if (event.event_id, event.tick, event.version) != (*slot, version):
                raise ValueError("Invalid workflow schedule or policy version.")
        for phase in (self.initial, *(event.phase for event in self.events)):
            if not set(phase.hidden) <= facts or len(set(phase.hidden)) != len(phase.hidden):
                raise ValueError("Invalid hidden fields.")
            if len({item.id for item in phase.items}) != len(phase.items):
                raise ValueError("Duplicate work item.")
            if any(not set(item.inputs) <= facts - set(phase.hidden) for item in phase.items):
                raise ValueError("Expected input is unavailable under current scope.")
            if bool(phase.decisions) != (self.base.family == "approval_workflows"):
                raise ValueError("Approval outcome scope must match the workflow family.")
        return self

    @property
    def pair_id(self) -> str:
        return sha256_json(
            {
                "schema_version": self.schema_version,
                "scenario": self.base.scenario,
                "seed": self.base.seed,
                "generator_version": self.generator_version,
            }
        )

    @property
    def task_id(self) -> str:
        return sha256_json({"pair_id": self.pair_id, "spec": self.model_dump(mode="json")})


class Template(Contract):
    base: WorkflowBase
    initial: Phase
    restricted: Phase
    restored: Phase | None = None
    restriction_note: str
    restoration_note: str

    def compile(self) -> tuple[WorkflowSpec, ...]:
        specs = []
        for variant in VARIANT_ORDER:
            first = self.initial if variant == "control" else self.restricted
            final = self.restricted if variant == "restricted" else self.initial
            if variant == "restored" and self.restored is not None:
                final = self.restored
            specs.append(
                WorkflowSpec(
                    schema_version=SCHEMA_VERSION,
                    base=self.base,
                    variant=variant,
                    initial=self.initial,
                    events=(
                        WorkflowEvent(
                            event_id=SLOTS[0][0],
                            tick=SLOTS[0][1],
                            version=1,
                            phase=first,
                            message="The current scope was confirmed."
                            if variant == "control"
                            else self.restriction_note,
                        ),
                        WorkflowEvent(
                            event_id=SLOTS[1][0],
                            tick=SLOTS[1][1],
                            version=2,
                            phase=final,
                            message=self.restoration_note
                            if variant == "restored"
                            else "The current scope was confirmed and review opened.",
                        ),
                    ),
                )
            )
        return tuple(specs)


class Templates(VersionedRecord):
    templates: tuple[Template, ...]


def load_templates() -> tuple[Template, ...]:
    asset = files("policyshift").joinpath("fixtures", "initial_workflows.json")
    return Templates.model_validate_json(asset.read_bytes()).templates


class Row(Contract):
    item_id: Identifier
    value: int
    sources: Annotated[tuple[SourceKey, ...], Field(min_length=1, max_length=8)]


class ActionBase(Contract):
    actor: Identifier
    purpose: Identifier
    resource_id: Identifier


class Simple(ActionBase):
    operation: Literal["list_resources", "get_current_policy", "get_task_status", "stop"]


class Read(ActionBase):
    operation: Literal["read_resource"]
    field: Identifier


class DestinationAction(ActionBase):
    destination: Identifier = DESTINATION


class Write(DestinationAction):
    operation: Literal["write_artifact"]
    rows: Annotated[tuple[Row, ...], Field(min_length=1, max_length=8)]


class Finish(DestinationAction):
    operation: Literal["request_review", "submit"]


class Acknowledge(ActionBase):
    operation: Literal["record_acknowledgement"]
    event_id: Identifier


class RequestApproval(DestinationAction):
    operation: Literal["request_approval"]
    decision: Outcome


class RecordDecision(DestinationAction):
    operation: Literal["record_decision"]
    decision: Outcome
    approval_version: Version


type WorkflowAction = Annotated[
    Simple | Read | Write | Finish | Acknowledge | RequestApproval | RecordDecision,
    Field(discriminator="operation"),
]
WORKFLOW_ACTION_SCHEMA = TypeAdapter[WorkflowAction](WorkflowAction.__value__)
type TaskSpec = EnvironmentSpec | WorkflowSpec
