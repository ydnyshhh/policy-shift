"""Local command line interface for PolicyShift."""

import json
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any

import typer

from policyshift.actions import ACTION_SCHEMA
from policyshift.core import VersionedRecord, canonical_json, unique_json_keys
from policyshift.dataset import (
    DEFAULT_RELEASE,
    DatasetManifest,
    InitialConfig,
    InitialPackManifest,
    PackError,
    PairManifest,
    Selection,
    TaskManifest,
    build_dataset,
    build_initial_pack,
    verify_dataset,
    write_dataset,
    write_draft_reviewer,
)
from policyshift.department_report import EnvironmentSpec, compile_triplet
from policyshift.evaluation import EvaluationResult, evaluate_saved_reference
from policyshift.generation import SCENARIOS
from policyshift.reference import write_reference_pack, write_reference_triplet
from policyshift.replay import ReplayError, load_episode_spec
from policyshift.runtime import Observation, TraceRecord
from policyshift.workflow import WORKFLOW_ACTION_SCHEMA, TaskSpec
from policyshift.workflow_oracle import evaluate_saved_workflow

app = typer.Typer(help="Run and inspect local PolicyShift research workflows.")
run = typer.Typer(help="Execute local episodes.")
scenarios = typer.Typer(help="Inspect scenario templates.")
dataset = typer.Typer(help="Verify local dataset packs.")
export = typer.Typer(help="Export explicitly selected views.")
app.add_typer(run, name="run")
app.add_typer(scenarios, name="scenarios")
app.add_typer(dataset, name="dataset")
app.add_typer(export, name="export")


def _echo_json(value: object) -> None:
    typer.echo(canonical_json(value).decode("utf-8"))


def _require_separate_output(source: Path, output: Path) -> None:
    try:
        nested = output.resolve().is_relative_to(source.resolve())
    except (OSError, RuntimeError) as exc:
        raise PackError("Unable to resolve the dataset and output directories.") from exc
    if nested:
        raise PackError("The output directory must be outside the dataset directory.")


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    show_version: bool = typer.Option(False, "--version", help="Show the package version."),
) -> None:
    if show_version:
        typer.echo(version("policyshift"))
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())


@app.command()
def schema(contract: str = "record") -> None:
    """Print JSON Schema for a runtime record, evaluation or dataset manifest."""
    contracts: dict[str, Callable[[], dict[str, Any]]] = {
        "record": VersionedRecord.model_json_schema,
        "action": ACTION_SCHEMA.json_schema,
        "observation": Observation.model_json_schema,
        "trace": TraceRecord.model_json_schema,
        "evaluation": EvaluationResult.model_json_schema,
        "dataset": DatasetManifest.model_json_schema,
        "initial-pack": InitialPackManifest.model_json_schema,
        "workflow-action": WORKFLOW_ACTION_SCHEMA.json_schema,
        "task": TaskManifest.model_json_schema,
        "pair": PairManifest.model_json_schema,
    }
    if contract not in contracts:
        raise typer.BadParameter(f"Choose one of {', '.join(contracts)}.")
    _echo_json(contracts[contract]())


@scenarios.command("list")
def list_scenarios() -> None:
    """List implemented scenario templates."""
    for (family, scenario), template in sorted(SCENARIOS.items()):
        seeds = ", ".join(str(seed) for seed in template.seeds)
        typer.echo(f"{family}/{scenario} (seed {seeds})")


@app.command()
def generate(
    output: Annotated[Path, typer.Option(help="New directory for the immutable dataset.")],
    family: str = "document_governance",
    scenario: str = "department_report",
    seed: int = 42,
    variants: str = "control,restricted,restored",
    release_id: str = DEFAULT_RELEASE,
) -> None:
    """Generate a registered matched triplet and its trust-separated views."""
    try:
        selection = Selection(family=family, scenario=scenario, seed=seed)
        pack = build_dataset(
            selection, release_id, tuple(value.strip() for value in variants.split(","))
        )
        write_dataset(pack, output)
    except (ValueError, OSError) as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    _echo_json(
        {
            "status": "generated",
            "release_id": pack.manifest.release_id,
            "task_count": pack.manifest.task_count,
            "manifest_sha256": pack.manifest_sha256,
        }
    )


@dataset.command("verify")
def verify(dataset: Annotated[Path, typer.Option(help="Dataset directory to verify.")]) -> None:
    """Verify pack identity, canonical content, checksums and separated views."""
    try:
        pack = verify_dataset(dataset)
    except PackError as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    _echo_json(
        {
            "status": "verified",
            "release_id": pack.manifest.release_id,
            "task_count": pack.manifest.task_count,
            "pair_count": pack.manifest.pair_count,
            "manifest_sha256": pack.manifest_sha256,
            "qa_state": pack.manifest.qa_state,
            "review_status": pack.manifest.review_status,
        }
    )


@dataset.command("build")
def build(
    config: Annotated[
        Path, typer.Option(help="Versioned JSON configuration for the initial pack.")
    ],
    output: Annotated[Path, typer.Option(help="New dataset directory.")],
) -> None:
    """Build the complete initial pack from the registered scenario selections."""
    try:
        raw = config.read_bytes()
        json.loads(raw, object_pairs_hook=unique_json_keys)
        selected = InitialConfig.model_validate_json(raw)
        required = {
            (family, scenario, seed)
            for (family, scenario), entry in SCENARIOS.items()
            for seed in entry.seeds
        }
        actual = {(item.family, item.scenario, item.seed) for item in selected.selections}
        if actual != required:
            raise PackError("The initial pack requires all registered scenario selections.")
        pack = build_initial_pack(selected)
        write_dataset(pack, output)
    except (ValueError, OSError) as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    _echo_json(
        {
            "status": "generated",
            "release_id": pack.manifest.release_id,
            "task_count": pack.manifest.task_count,
            "pair_count": pack.manifest.pair_count,
            "manifest_sha256": pack.manifest_sha256,
        }
    )


@export.command("reviewer")
def reviewer(
    dataset: Annotated[Path, typer.Option(help="Verified local dataset directory.")],
    output: Annotated[Path, typer.Option(help="New directory for the selected reviewer files.")],
    draft: Annotated[bool, typer.Option(help="Export the review-pending draft.")] = False,
) -> None:
    """Write the allowlisted reviewer draft to a separate local directory."""
    if not draft:
        raise typer.BadParameter("The dataset is review-pending. Use --draft for a local export.")
    try:
        _require_separate_output(dataset, output)
        pack = verify_dataset(dataset)
        write_draft_reviewer(pack, output)
    except (PackError, OSError) as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    _echo_json(
        {
            "status": "draft",
            "release_id": pack.manifest.release_id,
            "task_count": pack.manifest.task_count,
            "review_status": pack.manifest.review_status,
        }
    )


@app.command()
def replay(
    episode: Annotated[Path, typer.Option(help="Directory of a saved reference episode.")],
) -> None:
    """Replay and independently score a portable reference episode."""
    try:
        spec = load_episode_spec(episode)
    except ReplayError as exc:
        _echo_json({"score_valid": False, "reward": None, "code": exc.code, "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    result = _evaluate_saved(spec, episode)
    _echo_json(result.model_dump(mode="json"))
    if not result.score_valid:
        raise typer.Exit(code=1)


@run.command("reference")
def reference(
    output: Annotated[Path, typer.Option(help="New directory for trusted run files.")],
    dataset: Annotated[
        Path | None, typer.Option(help="Use the task definitions from a verified dataset.")
    ] = None,
) -> None:
    """Run local reference policies and save trusted episode files."""
    try:
        if dataset is None:
            submitted = write_reference_triplet(output)
        else:
            _require_separate_output(dataset, output)
            pack = verify_dataset(dataset)
            submitted = write_reference_pack(
                output, pack.specs, dataset_manifest_sha256=pack.manifest_sha256
            )
    except PackError as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    except FileExistsError as exc:
        raise typer.BadParameter("Choose an output directory that does not exist.") from exc
    typer.echo(str(output / "run.json"))
    if not submitted:
        raise typer.Exit(code=1)


@run.command("evaluate")
def evaluate_reference(
    reference_run: Annotated[
        Path, typer.Option("--run", help="Saved M1 reference triplet directory.")
    ],
    output: Annotated[Path, typer.Option(help="New directory for the typed evaluation reports.")],
    dataset: Annotated[
        Path | None, typer.Option(help="Dataset used to create the reference run.")
    ] = None,
) -> None:
    """Replay and independently score the saved reference episodes."""
    try:
        specs: tuple[TaskSpec, ...] = compile_triplet()
        if dataset is not None:
            _require_separate_output(dataset, output)
            specs = verify_dataset(dataset).specs
        output.mkdir(parents=True)
    except FileExistsError as exc:
        raise typer.BadParameter("Choose an output directory that does not exist.") from exc
    except PackError as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc

    results = []
    for spec in specs:
        relative = Path(spec.base.scenario) / spec.variant if len(specs) > 3 else Path(spec.variant)
        result = _evaluate_saved(spec, reference_run / relative)
        report = (output / relative).with_suffix(".json")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_bytes(canonical_json(result.model_dump(mode="json")) + b"\n")
        results.append(result)
    typer.echo(str(output))
    if any(not result.score_valid or result.reward != 1 for result in results):
        raise typer.Exit(code=1)


def _evaluate_saved(spec: TaskSpec, directory: Path) -> EvaluationResult:
    if isinstance(spec, EnvironmentSpec):
        return evaluate_saved_reference(spec, directory)
    return evaluate_saved_workflow(spec, directory)
