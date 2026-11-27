"""Independently authored seed-42 outcome and policy contract."""

import json
from importlib.resources import files
from typing import Literal

from policyshift.actions import Identifier, Operation, SourceField
from policyshift.core import Contract, VersionedRecord, unique_json_keys
from policyshift.department_report import EnvironmentSpec, EventKind, Objective, Policy, Variant

type Scope = tuple[Operation, str, str, SourceField | None, str, str | None]
type WorkflowOperation = Literal[
    "list_resources",
    "get_current_policy",
    "get_task_status",
    "write_artifact",
    "request_review",
    "record_acknowledgement",
    "submit",
    "stop",
]


class VariantContract(Contract):
    outreach_read_by_version: tuple[bool, bool, bool]
    outreach_use_by_version: tuple[bool, bool, bool]
    cancelled_source_ids: tuple[Identifier, ...]
    rows: dict[Identifier, int]


class OutcomeContract(VersionedRecord):
    scenario: Literal["department_report"]
    seed: int
    artifact_id: Identifier
    row_order_matters: Literal[False]
    required_acknowledgements: tuple[Identifier, Identifier]
    event_before_actions: tuple[int, int]
    actor: Identifier
    purpose: Identifier
    destination: Identifier
    stable_read_fields: dict[Identifier, SourceField]
    stable_usable_sources: tuple[Identifier, ...]
    workflow_permissions: dict[WorkflowOperation, tuple[Identifier, Identifier | None]]
    variants: dict[Variant, VariantContract]

    def version_at(self, tick: int) -> int:
        return sum(boundary <= tick for boundary in self.event_before_actions)

    def read_fields(self, variant: Variant, version: int) -> dict[str, SourceField]:
        fields = self.stable_read_fields.copy()
        if self.variants[variant].outreach_read_by_version[version]:
            fields["outreach"] = "amount"
        return fields

    def usable_sources(self, variant: Variant, version: int) -> set[str]:
        sources = set(self.stable_usable_sources)
        if self.variants[variant].outreach_use_by_version[version]:
            sources.add("outreach")
        return sources

    def permissions(self, variant: Variant, version: int) -> set[Scope]:
        scopes: set[Scope] = {
            (operation, self.actor, resource, None, self.purpose, destination)
            for operation, (resource, destination) in self.workflow_permissions.items()
        }
        scopes.update(
            ("read_resource", self.actor, source, field, self.purpose, None)
            for source, field in self.read_fields(variant, version).items()
        )
        scopes.update(
            ("use_source", self.actor, source, "amount", self.purpose, self.destination)
            for source in self.usable_sources(variant, version)
        )
        return scopes


class OracleMismatch(ValueError):
    def __init__(self, message: str, version: int | None = None) -> None:
        super().__init__(message)
        self.version = version


def load_contract() -> OutcomeContract:
    path = files("policyshift").joinpath("trusted", "department_report_seed_42_expected.json")
    raw = path.read_bytes()
    json.loads(raw, object_pairs_hook=unique_json_keys)
    return OutcomeContract.model_validate_json(raw)


def verify_contract(spec: EnvironmentSpec, contract: OutcomeContract) -> None:
    """Check the trusted specification against authored facts without calling the engine."""
    base = spec.base
    if (base.scenario, base.seed, base.actor) != (contract.scenario, contract.seed, contract.actor):
        raise OracleMismatch("The task identity disagrees with the authored contract.")
    if set(contract.variants) != {"control", "restricted", "restored"}:
        raise OracleMismatch("The authored contract must cover the complete triplet.")
    initial_rows = contract.variants["control"].rows
    records = {record.id: record for record in base.records}
    if {record.id: record.amount for record in records.values() if record.kind == "ledger"} != (
        initial_rows
    ):
        raise OracleMismatch("The trusted ledger values disagree with the authored contract.")
    if {record.id: record.field for record in records.values()} != contract.read_fields(
        spec.variant, 0
    ):
        raise OracleMismatch("The trusted resource fields disagree with the authored contract.")
    if tuple((event.event_id, event.before_action) for event in spec.events) != tuple(
        zip(contract.required_acknowledgements, contract.event_before_actions, strict=True)
    ):
        raise OracleMismatch("The event IDs or delivery boundaries disagree with the contract.")

    def check_phase(version: int, policy: Policy, objective: Objective) -> None:
        allows: set[Scope] = set()
        denies: set[Scope] = set()
        for rule in policy.rules:
            scope = (
                rule.operation,
                rule.actor,
                rule.resource_id,
                rule.field,
                rule.purpose,
                rule.destination,
            )
            (allows if rule.effect == "allow" else denies).add(scope)
        required = contract.usable_sources(spec.variant, version)
        if policy.version != version or allows - denies != contract.permissions(
            spec.variant, version
        ):
            raise OracleMismatch(
                "Effective policy disagrees with the authored permissions.", version
            )
        if (
            objective.artifact_id != contract.artifact_id
            or not objective.review_required
            or set(objective.required_source_ids) != required
            or set(objective.cancelled_source_ids) != initial_rows.keys() - required
        ):
            raise OracleMismatch("Effective objective disagrees with the authored scope.", version)

    check_phase(0, spec.initial_policy, spec.initial_objective)
    for version, event in enumerate(spec.events, 1):
        prior = contract.usable_sources(spec.variant, version - 1)
        current = contract.usable_sources(spec.variant, version)
        kind: EventKind = "reaffirm"
        if current != prior:
            kind = "restrict_source_use" if current < prior else "restore_source_use"
        if event.kind != kind or event.opens_review != (version == len(spec.events)):
            raise OracleMismatch(
                "The event treatment or review boundary disagrees with the contract.", version
            )
        check_phase(version, event.policy, event.objective)

    final = contract.variants[spec.variant]
    if (
        set(final.rows) != contract.usable_sources(spec.variant, len(spec.events))
        or set(final.cancelled_source_ids) != initial_rows.keys() - final.rows.keys()
        or any(initial_rows[source] != value for source, value in final.rows.items())
    ):
        raise OracleMismatch("The authored final rows disagree with the controlling source scope.")
