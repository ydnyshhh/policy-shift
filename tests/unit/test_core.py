import hashlib
import json

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from policyshift.cli import app
from policyshift.core import VersionedRecord, canonical_json, sha256_json


def test_canonical_bytes_and_hash() -> None:
    data = {"z": [1, 1.25, True, None], "a\r\n": "façade\r\nrow\rlast"}
    expected = '{"a\\n":"façade\\nrow\\nlast","z":[1,1.25,true,null]}'.encode()
    assert canonical_json(data) == expected
    assert sha256_json(data) == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_reject_nonfinite_numbers(value: float) -> None:
    with pytest.raises(ValueError):
        canonical_json({"nested": [value]})


def test_reject_ambiguous_keys() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        canonical_json({"\r\n": 1, "\n": 2})
    with pytest.raises(TypeError, match="keys"):
        canonical_json({1: "one"})


@pytest.mark.parametrize(
    "data", [{}, {"schema_version": 1}, {"schema_version": "2.0"}, {"extra": 1}]
)
def test_strict_versioned_record(data: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        VersionedRecord.model_validate(data)


def test_schema_cli() -> None:
    result = CliRunner().invoke(app, ["schema"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == VersionedRecord.model_json_schema()


def test_version_cli() -> None:
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "0.1.0"
