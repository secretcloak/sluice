"""Calls that wait for a person, and the answers.

The gateway and the `sluice approve` command are different processes, so they share a small
SQLite database.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id        TEXT PRIMARY KEY,
    session   TEXT NOT NULL,
    call_hash TEXT NOT NULL,
    tool      TEXT NOT NULL,
    arguments TEXT NOT NULL,
    reason    TEXT NOT NULL,
    state     TEXT NOT NULL CHECK (state IN ('waiting', 'approved', 'denied')),
    expires   REAL NOT NULL,
    UNIQUE (session, call_hash)
)
"""
_COLUMNS = "id, tool, arguments, reason, state"


@dataclass(frozen=True)
class Request:
    id: str
    tool: str
    arguments: str
    reason: str
    state: str
    # Only known in the shared service.
    agent: str = ""
    session: str = ""
    expires: float = 0


class Approvals:
    """An approval covers one exact call, in one session, once, for a limited time."""

    def __init__(
        self, state: Path, ttl: float = 600, clock: Callable[[], float] = time.time
    ) -> None:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._path, self._ttl, self._clock = state / "approvals.db", ttl, clock
        self._path.touch(mode=0o600)  # waiting calls can contain private data
        with self._open():
            pass

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        """One transaction. Expired requests are gone before anything else is looked at."""
        with closing(sqlite3.connect(self._path, timeout=10, isolation_level=None)) as db:
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SCHEMA)
            db.execute("DELETE FROM requests WHERE expires <= ?", (self._clock(),))
            yield db
            db.execute("COMMIT")

    def hold(self, session: str, tool: str, arguments: dict[str, Any], reason: str) -> Request:
        """Ask a person about a call. Repeating the same call finds the same request."""
        key = (session, call_hash(tool, arguments))
        with self._open() as db:
            db.execute(
                "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?)"
                " ON CONFLICT (session, call_hash) DO NOTHING",
                (
                    secrets.token_hex(4),
                    *key,
                    tool,
                    json.dumps(arguments, sort_keys=True),
                    reason,
                    self._clock() + self._ttl,
                ),
            )
            row = db.execute(
                f"SELECT {_COLUMNS} FROM requests WHERE session = ? AND call_hash = ?", key
            ).fetchone()
            return Request(*row)

    def use(self, session: str, tool: str, arguments: dict[str, Any]) -> str | None:
        """Use up the approval for this call. Returns its id, or None if there is none."""
        with self._open() as db:
            row = db.execute(
                "DELETE FROM requests WHERE session = ? AND call_hash = ? AND state = 'approved'"
                " RETURNING id",
                (session, call_hash(tool, arguments)),
            ).fetchone()
            return row[0] if row else None

    def answer(self, key: str, approve: bool) -> bool:
        """Store a person's answer. False if the request is unknown, answered or expired."""
        with self._open() as db:
            done = db.execute(
                "UPDATE requests SET state = ? WHERE id = ? AND state = 'waiting'",
                ("approved" if approve else "denied", key),
            )
            return done.rowcount == 1

    def waiting(self) -> list[Request]:
        with self._open() as db:
            rows = db.execute(
                f"SELECT {_COLUMNS} FROM requests WHERE state = 'waiting' ORDER BY expires"
            )
            return [Request(*row) for row in rows]


def call_hash(tool: str, arguments: dict[str, Any]) -> str:
    body = json.dumps([tool, arguments], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()
