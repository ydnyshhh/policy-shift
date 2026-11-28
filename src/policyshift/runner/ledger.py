"""Crash-safe local reservations and settlements in the standard SQLite journal."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

from policyshift.core import canonical_json
from policyshift.dataset import PackError, _reject_alias
from policyshift.runner.interface import Limits, Reply, Request

type Status = Literal["reserved", "ok", "rejected", "unknown", "blocked"]

SCHEMA = """
CREATE TABLE run (id TEXT NOT NULL, plan TEXT NOT NULL);
CREATE TABLE request (
    seq INTEGER PRIMARY KEY, assignment TEXT NOT NULL, turn INTEGER NOT NULL,
    request_id TEXT UNIQUE NOT NULL, body TEXT NOT NULL, reservation INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('reserved','ok','rejected','unknown','blocked')),
    reply TEXT, reason TEXT, debited INTEGER NOT NULL DEFAULT 0, UNIQUE (assignment, turn)
);
CREATE TABLE episode (assignment TEXT PRIMARY KEY, body TEXT NOT NULL);
"""


def encode(model: Request | Reply) -> str:
    return canonical_json(model.model_dump(mode="json")).decode()


@dataclass(frozen=True)
class Entry:
    seq: int
    assignment: str
    turn: int
    request_id: str
    body: str
    reservation: int
    status: Status
    raw_reply: str | None
    reason: str | None
    debited: int

    @property
    def reply(self) -> Reply | None:
        return Reply.model_validate_json(self.raw_reply) if self.raw_reply is not None else None

    @property
    def input_bytes(self) -> int:
        return len(self.body.encode())

    @property
    def output_bytes(self) -> int:
        reply = self.reply
        return len(reply.raw_action.encode()) if reply and reply.raw_action is not None else 0

    @property
    def settled_units(self) -> int:
        return self.input_bytes + self.output_bytes if self.status in ("ok", "rejected") else 0

    @property
    def held_units(self) -> int:
        return self.reservation if self.status in ("reserved", "unknown") else 0


def reserve_quote(body: str, prior_units: int, limits: Limits) -> tuple[int, str | None]:
    size = len(body.encode())
    quote = size + limits.max_output_bytes
    if size > limits.max_input_bytes:
        return 0, "input_limit"
    if prior_units + quote > limits.max_simulated_units:
        return 0, "run_budget"
    return quote, None


def settlement(request_id: str, reply: Reply, limits: Limits) -> tuple[Status, str | None]:
    if reply.request_id != request_id:
        return "unknown", "request_identity_mismatch"
    if reply.raw_action is not None and len(reply.raw_action.encode()) > limits.max_output_bytes:
        return "unknown", "output_limit"
    if reply.status == "unknown":
        return "unknown", "provider_unconfirmed"
    return reply.status, None


@contextmanager
def writer_lock(root: Path) -> Iterator[None]:
    _reject_alias(root)
    path = root / "writer.sqlite3"
    _reject_alias(path)
    with closing(sqlite3.connect(path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise PackError("Another collector holds the run writer lock.") from exc
        yield


class Ledger:
    def __init__(self, conn: sqlite3.Connection, plan_sha256: str, *, initialize: bool) -> None:
        self.conn = conn
        if initialize:
            self.conn.executescript(SCHEMA)
            with self.conn:
                self.conn.execute("INSERT INTO run VALUES (?, ?)", (str(uuid4()), plan_sha256))
        identity = self.conn.execute("SELECT id, plan FROM run").fetchall()
        if len(identity) != 1 or identity[0][1] != plan_sha256:
            raise PackError("Run journal does not belong to the frozen plan.")
        self.run_id = cast(str, identity[0][0])

    def entries(self) -> tuple[Entry, ...]:
        return tuple(
            Entry(*row)
            for row in self.conn.execute(
                "SELECT seq, assignment, turn, request_id, body, reservation, "
                "status, reply, reason, debited "
                "FROM request ORDER BY seq"
            )
        )

    def episodes(self) -> dict[str, str]:
        return dict(self.conn.execute("SELECT assignment, body FROM episode"))

    def reserve(
        self, assignment: str, turn: int, request: Request, limits: Limits
    ) -> tuple[int, str | None]:
        raw = encode(request)
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            (used,) = self.conn.execute(
                "SELECT COALESCE(SUM(debited + CASE WHEN status IN ('reserved', 'unknown') "
                "THEN reservation ELSE 0 END), 0) FROM request"
            ).fetchone()
            amount, reason = reserve_quote(raw, used, limits)
            cursor = self.conn.execute(
                "INSERT INTO request "
                "(assignment, turn, request_id, body, reservation, status, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    assignment,
                    turn,
                    request.request_id,
                    raw,
                    amount,
                    "blocked" if reason else "reserved",
                    reason,
                ),
            )
        if cursor.lastrowid is None:
            raise PackError("The request reservation did not produce a journal identity.")
        return cursor.lastrowid, reason

    def settle(self, seq: int, status: Status, reason: str | None, reply: Reply | None) -> None:
        with self.conn:
            output_bytes = len(reply.raw_action.encode()) if reply and reply.raw_action else 0
            cursor = self.conn.execute(
                "UPDATE request SET status = ?, reason = ?, reply = ?, debited = "
                "CASE WHEN ? IN ('ok', 'rejected') THEN length(CAST(body AS BLOB)) + ? ELSE 0 END "
                "WHERE seq = ? AND status = 'reserved'",
                (
                    status,
                    reason,
                    None if reply is None else encode(reply),
                    status,
                    output_bytes,
                    seq,
                ),
            )
            if cursor.rowcount != 1:
                raise PackError("Only a recorded unresolved reservation may settle once.")

    def save(self, assignment: str, episode: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO episode VALUES (?, ?)", (assignment, episode))


@contextmanager
def open_ledger(
    root: Path, plan_sha256: str, *, initialize: bool = False, readonly: bool = False
) -> Iterator[Ledger]:
    _reject_alias(root)
    path = root / "run.sqlite3"
    _reject_alias(path)
    mode = "ro" if readonly else "rwc" if initialize else "rw"
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True)) as conn:
        if readonly:
            conn.execute("BEGIN")
            if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise PackError("The run journal did not pass its database integrity check.")
        else:
            conn.execute("PRAGMA synchronous = FULL")
        yield Ledger(conn, plan_sha256, initialize=initialize)
