"""Canonical encoding and the base for versioned data contracts."""

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
type SchemaVersion = Literal["1.0"]
SCHEMA_VERSION: SchemaVersion = "1.0"


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class VersionedRecord(Contract):
    schema_version: SchemaVersion


def _normalise_text(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _normalise(value: object) -> JsonValue:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _normalise_text(value)
    if isinstance(value, list):
        return [_normalise(item) for item in value]
    if isinstance(value, dict):
        result: dict[str, JsonValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            key = _normalise_text(key)
            if key in result:
                raise ValueError("Duplicate JSON key after line-ending normalisation")
            result[key] = _normalise(item)
        return result
    raise TypeError(f"Unsupported JSON value type: {type(value).__name__}")


def canonical_json(value: object) -> bytes:
    return json.dumps(
        _normalise(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def sha256_json(value: object) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def unique_json_keys(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result
