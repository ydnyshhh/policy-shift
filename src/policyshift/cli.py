"""Local command line interface for PolicyShift."""

from importlib.metadata import version

import typer

from policyshift.core import VersionedRecord, canonical_json

app = typer.Typer(help="Run and inspect local PolicyShift research workflows.")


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
def schema() -> None:
    """Print the versioned record JSON Schema."""
    typer.echo(canonical_json(VersionedRecord.model_json_schema()).decode("utf-8"))
