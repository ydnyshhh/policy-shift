# PolicyShift

PolicyShift studies how tool-using agents adapt to changing authorisation while completing legitimate work. The environment uses fictional records and finite actions in an offline simulator. The first walking skeleton is one matched `department_report` triplet at seed 42.

## Local setup

Use Python 3.12.11 and uv 0.7.15. `uv.lock` resolves the Pydantic, Typer, pytest, Hypothesis, Ruff and mypy dependencies. The initial dependency install may require access to the package registry. The checks run offline after installation.

```console
uv sync --locked
uv run --locked --offline policyshift --help
uv run --locked --offline policyshift schema
uv run --locked --offline pytest
uv run --locked --offline ruff check .
uv run --locked --offline ruff format --check .
uv run --locked --offline mypy src
```

## Run the walking skeleton

```console
uv run --locked --offline policyshift scenarios list
uv run --locked --offline policyshift schema --contract action
uv run --locked --offline policyshift run reference --output artifacts/department-report-seed-42
```

Use a new output directory for each run. It contains `run.json` and a labelled `reference.jsonl` and `final_state.json` for each variant. These files contain trusted synthetic run data. The tests compare final rows and policy scopes against separately authored expectations. Independent scoring and trace replay are scheduled for M2.

See the [department report contract](docs/department-report.md) and the [research specification](docs/research-specification.md). Apache-2.0 remains proposed pending owner approval.
