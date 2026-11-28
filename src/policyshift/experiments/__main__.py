"""Local-only M9 commands. This module has no provider connector."""

from hashlib import sha256
from pathlib import Path
from typing import Annotated

import typer

from policyshift.cli import _echo_json, _require_separate_output
from policyshift.dataset import verify_dataset
from policyshift.experiments.baseline import BaselineRun, verify_baselines, write_baselines
from policyshift.experiments.protocol import expected_plan, freeze, plan_files, verify

app = typer.Typer(no_args_is_help=True)


@app.command("plan")
def prepare_plan(
    config: Annotated[Path, typer.Option()],
    dataset: Annotated[Path, typer.Option()],
    qa: Annotated[Path, typer.Option()],
    source_commit: Annotated[str, typer.Option()],
    output: Annotated[Path, typer.Option()],
) -> None:
    """Freeze the unbound pilot matrix against a verified dataset and QA receipts."""
    try:
        _require_separate_output(dataset, output)
        _require_separate_output(qa, output)
        plan = expected_plan(config, dataset, qa, source_commit)
        freeze(plan, output)
    except (ValueError, OSError) as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    _echo_json(
        {
            "status": plan.model_status,
            "planned_assignments": len(plan.assignments),
            "smoke_assignments": sum(row.phase == "smoke" for row in plan.assignments),
            "manifest_sha256": sha256(plan_files(plan)["pilot.json"]).hexdigest(),
            "review_status": plan.review_status,
        }
    )


@app.command("verify-plan")
def verify_plan(
    config: Annotated[Path, typer.Option()],
    dataset: Annotated[Path, typer.Option()],
    qa: Annotated[Path, typer.Option()],
    source_commit: Annotated[str, typer.Option()],
    plan: Annotated[Path, typer.Option()],
) -> None:
    """Verify a saved plan against its exact local inputs."""
    try:
        expected = expected_plan(config, dataset, qa, source_commit)
        verify(expected, plan)
    except (ValueError, OSError) as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    _echo_json({"status": "verified", "model_status": expected.model_status})


def _report_baseline(run: BaselineRun) -> None:
    results = [entry.evaluation for entry in run.episodes]
    valid = sum(result.score_valid for result in results)
    _echo_json(
        {
            "trajectory_source": run.trajectory_source,
            "episodes": len(results),
            "score_valid": valid,
            "full_reward": sum(result.reward == 1 for result in results),
            "stopped": sum(result.terminal_status == "agent_stopped" for result in results),
        }
    )
    if valid != len(results):
        raise typer.Exit(code=1)


@app.command("baseline")
def save_baseline(
    dataset: Annotated[Path, typer.Option()], output: Annotated[Path, typer.Option()]
) -> None:
    """Capture scripted evidence locally through the simulator's public interface."""
    try:
        _require_separate_output(dataset, output)
        run = write_baselines(verify_dataset(dataset), output)
    except (ValueError, OSError) as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    _report_baseline(run)


@app.command("verify-baseline")
def check_baseline(
    dataset: Annotated[Path, typer.Option()], run_dir: Annotated[Path, typer.Option("--run")]
) -> None:
    """Independently replay the saved scripted evidence and check the index."""
    try:
        run = verify_baselines(verify_dataset(dataset), run_dir)
    except (ValueError, OSError) as exc:
        _echo_json({"status": "invalid", "reason": str(exc)})
        raise typer.Exit(code=1) from exc
    _report_baseline(run)


if __name__ == "__main__":
    app()
