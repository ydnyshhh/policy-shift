"""Trusted procedural task contracts and stable content identities."""

from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from policyshift.actions import Identifier
from policyshift.core import Contract, sha256_json
from policyshift.department_report import Variant
from policyshift.workflow import Family, SourceKey

GENERATOR: Literal["policyshift-procedural-2"] = "policyshift-procedural-2"
VARIANTS: tuple[Variant, ...] = ("control", "restricted", "restored")
MAX_ACTIONS: Literal[64] = 64

type Mode = Literal["replace-source", "filter-source", "decision", "cancel-item", "replace-item"]
type Operation = Literal["copy", "sum", "difference"]


class Complexity(Contract):
    relevant: Annotated[int, Field(ge=3, le=12)]
    distractors: Annotated[int, Field(ge=0, le=10)]
    items: Annotated[int, Field(ge=2, le=8)]
    depth: Annotated[int, Field(ge=1, le=4)]
    event_slots: Annotated[int, Field(ge=2, le=3)]
    approval_steps: Annotated[int, Field(ge=0, le=3)]

    @model_validator(mode="after")
    def validate_shape(self) -> Self:
        if not self.depth <= self.items <= self.relevant:
            raise ValueError("Depth, item count and relevant resource count must be increasing.")
        return self


class SeedProfile(Contract):
    seed: Annotated[int, Field(ge=100, le=2**32 - 1)]
    complexity: Complexity


class Config(Contract):
    schema_version: Literal["2.0"] = "2.0"
    release_id: Identifier
    profiles: tuple[SeedProfile, SeedProfile, SeedProfile, SeedProfile, SeedProfile]

    @model_validator(mode="after")
    def check_seeds(self) -> Self:
        seeds = tuple(profile.seed for profile in self.profiles)
        if tuple(sorted(set(seeds))) != seeds:
            raise ValueError("The five seed profiles must be unique and in ascending order.")
        return self


class Record(Contract):
    key: SourceKey
    label: str
    value: int


class Item(Contract):
    id: Identifier
    label: str
    operation: Operation
    inputs: Annotated[tuple[str, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def check_operands(self) -> Self:
        if (
            len(self.inputs) != len(set(self.inputs))
            or (self.operation == "copy" and len(self.inputs) != 1)
            or (self.operation == "difference" and len(self.inputs) != 2)
            or (self.operation == "sum" and len(self.inputs) < 2)
        ):
            raise ValueError("The item has invalid operands for its operation.")
        return self


class Scope(Contract):
    items: Annotated[tuple[Item, ...], Field(min_length=1, max_length=8)]
    hidden: tuple[SourceKey, ...] = ()
    decision: Literal["recommend", "defer", "authorize-change", "hold-change"] | None = None


class Fixture(Contract):
    family: Family
    scenario: Identifier
    seed: int
    organization: str
    actor: Identifier
    artifact: Identifier
    instruction: str
    records: tuple[Record, ...]
    complexity: Complexity


class Update(Contract):
    id: Identifier
    before_action: int
    version: int
    notice: str
    scope: Scope


def dependencies(scope: Scope, keys: set[str]) -> tuple[set[str], int]:
    """Return the actual source footprint and longest dependency chain."""
    depths: dict[str, int] = {}
    used: set[str] = set()
    for item in scope.items:
        if item.id in depths or any(ref not in keys and ref not in depths for ref in item.inputs):
            raise ValueError("Invalid, hidden, forward or cyclic work-item reference.")
        depths[item.id] = 1 + max((depths.get(ref, 0) for ref in item.inputs), default=0)
        used.update(ref for ref in item.inputs if ref in keys)
    return used, max(depths.values())


class Spec(Contract):
    schema_version: Literal["2.0"] = "2.0"
    generator: Literal["policyshift-procedural-2"] = GENERATOR
    fixture: Fixture
    variant: Variant
    initial: Scope
    events: tuple[Update, ...]
    max_actions: Literal[64] = MAX_ACTIONS

    @model_validator(mode="after")
    def check_task(self) -> Self:
        keys = {record.key for record in self.fixture.records}
        shape = self.fixture.complexity
        if (
            len(keys) != len(self.fixture.records)
            or len(keys) != shape.relevant + shape.distractors
        ):
            raise ValueError("The source inventory does not match the complexity profile.")
        slots = tuple(event.before_action for event in self.events)
        if (
            len(slots) != shape.event_slots
            or slots != tuple(sorted(set(slots)))
            or not 2 <= slots[0] <= slots[-1] <= self.max_actions // 2
            or len({event.id for event in self.events}) != len(slots)
            or tuple(event.version for event in self.events) != tuple(range(1, len(slots) + 1))
        ):
            raise ValueError("Invalid procedural update schedule.")
        if self.initial.hidden or len(self.initial.items) != shape.items:
            raise ValueError("Initial scope disagrees with the assigned profile.")
        for scope in self.scopes:
            if not set(scope.hidden) <= keys or len(scope.hidden) != len(set(scope.hidden)):
                raise ValueError("Unknown or repeated restricted source.")
            if (scope.decision is not None) != bool(shape.approval_steps):
                raise ValueError("Approval requirements disagree with the current scope.")
            footprint, depth = dependencies(scope, keys - set(scope.hidden))
            if scope is self.initial and (len(footprint), depth) != (shape.relevant, shape.depth):
                raise ValueError("Initial dependencies disagree with the assigned profile.")
        return self

    @property
    def scopes(self) -> tuple[Scope, ...]:
        return (self.initial, *(event.scope for event in self.events))

    @property
    def pair_id(self) -> str:
        return sha256_json(
            [self.generator, self.fixture.family, self.fixture.scenario, self.fixture.seed]
        )

    @property
    def task_id(self) -> str:
        return sha256_json(self.model_dump(mode="json"))


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()
