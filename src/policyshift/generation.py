"""Registry and deterministic selection of versioned matched scenarios."""

from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType

from policyshift.department_report import (
    EnvironmentSpec,
    Variant,
    compile_triplet,
    validate_triplet,
)

VARIANTS: tuple[Variant, ...] = ("control", "restricted", "restored")


@dataclass(frozen=True)
class ScenarioTemplate:
    seeds: tuple[int, ...]
    compile: Callable[[int], tuple[EnvironmentSpec, ...]]


SCENARIOS = MappingProxyType(
    {
        ("document_governance", "department_report"): ScenarioTemplate((42,), compile_triplet),
    }
)


def compile_registered(
    family: str,
    scenario: str,
    seed: int,
    variants: tuple[str, ...] = VARIANTS,
) -> tuple[EnvironmentSpec, ...]:
    template = SCENARIOS.get((family, scenario))
    if template is None:
        raise ValueError(f"Unknown scenario {family}/{scenario}.")
    if type(seed) is not int or seed not in template.seeds:
        raise ValueError(f"{family}/{scenario} supports seeds {template.seeds}.")
    if len(variants) != len(VARIANTS) or set(variants) != set(VARIANTS):
        raise ValueError("Generation requires one of each matched variant.")
    specs = template.compile(seed)
    validate_triplet(specs)
    return specs
