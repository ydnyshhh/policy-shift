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

See [Research specification](docs/research-specification.md) for policy, data and release semantics. Apache-2.0 remains proposed pending owner approval.
