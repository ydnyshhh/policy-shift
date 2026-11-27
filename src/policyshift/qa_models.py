"""Machine-readable evidence and status contracts for local release QA."""

from hashlib import sha256
from importlib.resources import files
from typing import Literal

from pydantic import JsonValue

from policyshift.core import Contract, VersionedRecord, sha256_json
from policyshift.dataset import Digest

type Gate = Literal[
    "Q01", "Q02", "Q03", "Q04", "Q05", "Q06", "Q07", "Q08", "Q09", "Q10", "Q11", "Q12", "Q13"
]
type Status = Literal["passed", "failed", "invalid", "not_run", "not_applicable"]
GATES: tuple[Gate, ...] = (
    "Q01",
    "Q02",
    "Q03",
    "Q04",
    "Q05",
    "Q06",
    "Q07",
    "Q08",
    "Q09",
    "Q10",
    "Q11",
    "Q12",
    "Q13",
)
STATUSES: tuple[Status, ...] = ("passed", "failed", "invalid", "not_run", "not_applicable")


class Receipt(VersionedRecord):
    check_id: Gate
    check_version: Literal["1.0"] = "1.0"
    task_id: Digest | None
    task_sha256: Digest | None
    pack_sha256: Digest | None
    fixture_id: str
    status: Status
    expected: dict[str, JsonValue]
    actual: dict[str, JsonValue] | None
    reason: str | None
    evidence_path: str | None
    evidence_sha256: Digest | None


class GateTotal(Contract):
    check_id: Gate
    counts: dict[Status, int]


class QASummary(VersionedRecord):
    release_id: str | None
    pack_sha256: Digest | None
    source_revision: Digest
    task_count: int
    receipt_count: int
    automated_status: Literal["passed", "blocked"]
    review_status: Literal["review_pending"] = "review_pending"
    counts: dict[Status, int]
    gates: tuple[GateTotal, ...]


def source_revision() -> str:
    """Identify exact package sources and authored assets without relying on Git metadata."""
    root = files("policyshift")
    paths = {
        path.name: sha256(path.read_bytes()).hexdigest()
        for path in root.iterdir()
        if path.name.endswith(".py")
    }
    for folder in ("fixtures", "trusted"):
        paths.update(
            {
                f"{folder}/{path.name}": sha256(path.read_bytes()).hexdigest()
                for path in root.joinpath(folder).iterdir()
                if path.name.endswith(".json")
            }
        )
    return sha256_json(paths)
