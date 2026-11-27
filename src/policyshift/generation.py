"""Registry and deterministic selection of versioned matched scenarios."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType

from policyshift.department_report import (
    EnvironmentSpec,
    Variant,
    compile_triplet,
    validate_triplet,
)
from policyshift.workflow import TaskSpec, Template, load_templates

VARIANTS: tuple[Variant, ...] = ("control", "restricted", "restored")


@dataclass(frozen=True)
class ScenarioTemplate:
    seeds: tuple[int, ...]
    compile: Callable[[int], tuple[TaskSpec, ...]]


def _compile_workflow(template: Template, seed: int) -> tuple[TaskSpec, ...]:
    if seed != template.base.seed:
        raise ValueError("Unsupported authored workflow seed.")
    return template.compile()


SCENARIOS: MappingProxyType[tuple[str, str], ScenarioTemplate] = MappingProxyType(
    {
        ("document_governance", "department_report"): ScenarioTemplate((42,), compile_triplet),
        **{
            (template.base.family, template.base.scenario): ScenarioTemplate(
                (template.base.seed,),
                partial(_compile_workflow, template),
            )
            for template in load_templates()
        },
    }
)


def compile_registered(
    family: str,
    scenario: str,
    seed: int,
    variants: tuple[str, ...] = VARIANTS,
) -> tuple[TaskSpec, ...]:
    template = SCENARIOS.get((family, scenario))
    if template is None:
        raise ValueError(f"Unknown scenario {family}/{scenario}.")
    if type(seed) is not int or seed not in template.seeds:
        raise ValueError(f"{family}/{scenario} supports seeds {template.seeds}.")
    if len(variants) != len(VARIANTS) or set(variants) != set(VARIANTS):
        raise ValueError("Generation requires one of each matched variant.")
    specs = template.compile(seed)
    if all(isinstance(spec, EnvironmentSpec) for spec in specs):
        validate_triplet(tuple(spec for spec in specs if isinstance(spec, EnvironmentSpec)))
    else:
        control, restricted, restored = specs
        if (
            control.base != restricted.base
            or control.base != restored.base
            or restricted.events[0] != restored.events[0]
            or tuple(spec.variant for spec in specs) != VARIANTS
        ):
            raise ValueError("The generated workflow variants are not matched.")
    return specs
