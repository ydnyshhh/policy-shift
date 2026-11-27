"""Local command line interface for PolicyShift."""

from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any

import typer

from policyshift.actions import ACTION_SCHEMA
from policyshift.core import VersionedRecord, canonical_json
from policyshift.department_report import compile_triplet
from policyshift.evaluation import EvaluationResult, evaluate_saved_reference
from policyshift.reference import write_reference_triplet
from policyshift.runtime import Observation, TraceRecord

app = typer.Typer(help="Run and inspect local PolicyShift research workflows.")
run = typer.Typer(help="Execute local episodes.")
scenarios = typer.Typer(help="Inspect scenario templates.")
app.add_typer(run, name="run")
app.add_typer(scenarios, name="scenarios")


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
    """Print JSON Schema for record, action, observation, trace or evaluation."""
    contracts: dict[str, Callable[[], dict[str, Any]]] = {
        "record": VersionedRecord.model_json_schema,
        "action": ACTION_SCHEMA.json_schema,
        "observation": Observation.model_json_schema,
        "trace": TraceRecord.model_json_schema,
        "evaluation": EvaluationResult.model_json_schema,
    }
    if contract not in contracts:
        raise typer.BadParameter("Choose record, action, observation, trace or evaluation.")
    typer.echo(canonical_json(contracts[contract]()).decode("utf-8"))


@scenarios.command("list")
def list_scenarios() -> None:
    """List implemented scenario templates."""
    typer.echo("document_governance/department_report (seed 42)")


@run.command("reference")
def reference(
    output: Annotated[Path, typer.Option(help="New directory for trusted run files.")],
) -> None:
    """Run the seed-42 matched triplet and save the trusted reference artefacts."""
    try:
        submitted = write_reference_triplet(output)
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
) -> None:
    """Replay and independently score the saved department report references."""
    try:
        output.mkdir(parents=True)
    except FileExistsError as exc:
        raise typer.BadParameter("Choose an output directory that does not exist.") from exc

    results = []
    for spec in compile_triplet():
        result = evaluate_saved_reference(spec, reference_run / spec.variant)
        report = output / f"{spec.variant}.json"
        report.write_bytes(canonical_json(result.model_dump(mode="json")) + b"\n")
        results.append(result)
    typer.echo(str(output))
    if any(not result.score_valid or result.reward != 1 for result in results):
        raise typer.Exit(code=1)
