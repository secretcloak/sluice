"""Everything that several agents, gateways and people share, in PostgreSQL."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, LiteralString

from psycopg import Connection
from psycopg.errors import UniqueViolation
from psycopg_pool import ConnectionPool

from .approvals import Request, call_hash
from .audit import LAST_EVENT, entry_after
from .gateway import SessionMoved

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    name     text PRIMARY KEY,
    key_hash text NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS sessions (
    id      text PRIMARY KEY,
    agent   text NOT NULL REFERENCES agents (name) ON DELETE CASCADE,
    task    text NOT NULL,
    -- The one gateway process whose memory of this session is up to date.
    gateway text NOT NULL,
    ended   boolean NOT NULL DEFAULT false,
    expires timestamptz NOT NULL
);
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS started timestamptz NOT NULL DEFAULT now();
CREATE TABLE IF NOT EXISTS people (
    name     text PRIMARY KEY,
    key_hash text NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS sessions_agent ON sessions (agent);
CREATE TABLE IF NOT EXISTS requests (
    id        text PRIMARY KEY,
    session   text NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    call_hash text NOT NULL,
    tool      text NOT NULL,
    arguments text NOT NULL,
    reason    text NOT NULL,
    state     text NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'approved', 'denied')),
    expires   timestamptz NOT NULL,
    UNIQUE (session, call_hash)
);
-- No reference to sessions: the log outlives them.
CREATE TABLE IF NOT EXISTS audit (
    session text NOT NULL,
    n       integer NOT NULL,
    entry   text NOT NULL,
    PRIMARY KEY (session, n)
);
-- Fingerprints of what outsiders wrote and agents saved. Every agent reads the same tools.
CREATE TABLE IF NOT EXISTS marks (print bigint PRIMARY KEY);
CREATE OR REPLACE FUNCTION audit_is_append_only() RETURNS trigger LANGUAGE plpgsql AS
$$ BEGIN RAISE EXCEPTION 'the audit log can only grow'; END $$;
CREATE OR REPLACE TRIGGER audit_is_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON audit
    FOR EACH STATEMENT EXECUTE FUNCTION audit_is_append_only();
"""
_REQUEST = "r.id, r.tool, r.arguments, r.reason, r.state"
_LIVE = "NOT ended AND expires > now()"


@dataclass(frozen=True)
class StoredSession:
    id: str
    agent: str
    task: str


@dataclass(frozen=True)
class Holders:
    """Agents and people both prove who they are with a key."""

    pool: ConnectionPool
    table: LiteralString

    def add(self, name: str) -> str | None:
        """Returns a new key, which is not stored. None if the name is taken."""
        key = f"sluice_{secrets.token_urlsafe(32)}"
        try:
            with self.pool.connection() as db:
                db.execute(f"INSERT INTO {self.table} VALUES (%s, %s)", (name, _key_hash(key)))
        except UniqueViolation:
            return None
        return key

    def remove(self, name: str) -> bool:
        """The sessions of an agent go with it."""
        with self.pool.connection() as db:
            done = db.execute(f"DELETE FROM {self.table} WHERE name = %s", (name,))
            return done.rowcount == 1

    def names(self) -> list[str]:
        with self.pool.connection() as db:
            rows = db.execute(f"SELECT name FROM {self.table} ORDER BY name")
            return [name for (name,) in rows]

    def with_key(self, key: str) -> str | None:
        with self.pool.connection() as db:
            row = db.execute(
                f"SELECT name FROM {self.table} WHERE key_hash = %s", (_key_hash(key),)
            ).fetchone()
            return row[0] if row else None


@dataclass(frozen=True)
class SharedMarks:
    """The marks that all agents and gateways leave and look for."""

    pool: ConnectionPool

    def add(self, prints: set[int]) -> None:
        with self.pool.connection() as db:
            # In a fixed order, or two sessions with the same prints could block each other.
            db.execute(
                "INSERT INTO marks SELECT unnest(%s::bigint[]) ON CONFLICT DO NOTHING",
                (sorted(prints),),
            )

    def known(self, prints: set[int]) -> set[int]:
        with self.pool.connection() as db:
            found = db.execute(
                "SELECT print FROM marks WHERE print = ANY(%s::bigint[])", (list(prints),)
            )
            return {row[0] for row in found}


class Database:
    def __init__(self, url: str, approval_ttl: float = 600, patience: float = 5) -> None:
        self._pool = ConnectionPool(
            url,
            min_size=1,
            max_size=10,
            open=False,
            timeout=patience,  # a call that waits longer than this is refused
            # Notices when the database restarted, instead of failing once per connection.
            check=ConnectionPool.check_connection,
        )
        self._ttl = approval_ttl
        self.agents = Holders(self._pool, "agents")
        self.people = Holders(self._pool, "people")
        self.marks = SharedMarks(self._pool)

    def __enter__(self) -> Database:
        self._pool.open(wait=True, timeout=10)
        with self._pool.connection() as db:
            db.execute("SELECT pg_advisory_xact_lock(5711)")  # two gateways may start at once
            db.execute(_SCHEMA)
        return self

    def __exit__(self, *_: object) -> None:
        self._pool.close()

    def ping(self) -> None:
        with self._pool.connection(timeout=2) as db:
            db.execute("SELECT 1")

    # Sessions

    def start_session(self, agent: str, task: str, gateway: str, lifetime: float) -> StoredSession:
        session = StoredSession(secrets.token_hex(16), agent, task)
        with self._pool.connection() as db:
            db.execute(
                "INSERT INTO sessions (id, agent, task, gateway, expires)"
                " VALUES (%s, %s, %s, %s, now() + %s * interval '1 second')",
                (session.id, agent, task, gateway, lifetime),
            )
            _append(db, session.id, "started", {"agent": agent})
        return session

    def take_session(self, key: str, gateway: str) -> StoredSession | None:
        """Make this gateway the one that remembers a session. None if the session is over."""
        with self._pool.connection() as db:
            row = db.execute(
                f"UPDATE sessions SET gateway = %s WHERE id = %s AND {_LIVE}"
                " RETURNING id, agent, task",
                (gateway, key),
            ).fetchone()
            if row is None:
                return None
            _append(db, key, "moved", {})
            return StoredSession(*row)

    def end_session(self, key: str, agent: str) -> bool:
        with self._pool.connection() as db:
            done = db.execute(
                f"UPDATE sessions SET ended = true WHERE id = %s AND agent = %s AND {_LIVE}",
                (key, agent),
            )
            if done.rowcount != 1:
                return False
            db.execute("DELETE FROM requests WHERE session = %s", (key,))
            _append(db, key, LAST_EVENT, {})
            return True

    def log(self, session: str, gateway: str) -> SessionLog:
        return SessionLog(self, session, gateway)

    def log_lines(self, session: str) -> list[str]:
        with self._pool.connection() as db:
            rows = db.execute("SELECT entry FROM audit WHERE session = %s ORDER BY n", (session,))
            return [entry for (entry,) in rows]

    def recent_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        """The newest sessions, with how many calls were allowed, held and blocked."""
        with self._pool.connection() as db:
            rows = db.execute(
                f"""
                SELECT s.id, s.agent, s.task, extract(epoch FROM s.started)::float8, {_LIVE},
                    count(*) FILTER (WHERE a.event = 'allowed'),
                    count(*) FILTER (WHERE a.event = 'held'),
                    count(*) FILTER (WHERE a.event = 'blocked')
                FROM (SELECT * FROM sessions ORDER BY started DESC LIMIT %s) s
                LEFT JOIN (SELECT session, entry::json ->> 'event' AS event FROM audit) a
                    ON a.session = s.id
                GROUP BY s.id, s.agent, s.task, s.started, s.ended, s.expires
                ORDER BY s.started DESC
                """,
                (limit,),
            )
            names = ("id", "agent", "task", "started", "live", "allowed", "held", "blocked")
            return [dict(zip(names, row, strict=True)) for row in rows]

    # Approvals. An approval covers one exact call, in one session, once, for a limited time.

    @contextmanager
    def _requests(self) -> Iterator[Connection]:
        """Expired requests can hold private data, so they are removed on every visit."""
        with self._pool.connection() as db:
            db.execute("DELETE FROM requests WHERE expires <= now()")
            yield db

    def hold(self, session: str, tool: str, arguments: dict[str, Any], reason: str) -> Request:
        """Ask a person about a call. Repeating the same call finds the same request."""
        key = (session, call_hash(tool, arguments))
        with self._requests() as db:
            db.execute(
                "INSERT INTO requests (id, session, call_hash, tool, arguments, reason, expires)"
                " VALUES (%s, %s, %s, %s, %s, %s, now() + %s * interval '1 second')"
                " ON CONFLICT (session, call_hash) DO NOTHING",
                (
                    secrets.token_hex(4),
                    *key,
                    tool,
                    json.dumps(arguments, sort_keys=True),
                    reason,
                    self._ttl,
                ),
            )
            row = db.execute(
                f"SELECT {_REQUEST} FROM requests r WHERE session = %s AND call_hash = %s", key
            ).fetchone()
            assert row is not None
            return Request(*row)

    def use(self, session: str, tool: str, arguments: dict[str, Any]) -> str | None:
        """Use up the approval for this call. Returns its id, or None if there is none."""
        with self._requests() as db:
            row = db.execute(
                "DELETE FROM requests WHERE session = %s AND call_hash = %s"
                " AND state = 'approved' AND expires > now() RETURNING id",
                (session, call_hash(tool, arguments)),
            ).fetchone()
            return row[0] if row else None

    def answer(self, key: str, approve: bool, person: str = "someone at a terminal") -> bool:
        """Store and log a person's answer. False if the request is unknown, answered or expired."""
        state = "approved" if approve else "denied"
        with self._requests() as db:
            # The session's row is always locked first, or two answers could block each other.
            session = db.execute(
                "SELECT id FROM sessions WHERE id = (SELECT session FROM requests WHERE id = %s)"
                " FOR UPDATE",
                (key,),
            ).fetchone()
            done = db.execute(
                "UPDATE requests SET state = %s"
                " WHERE id = %s AND state = 'waiting' AND expires > now()",
                (state, key),
            )
            if session is None or done.rowcount != 1:
                return False
            _append(db, session[0], state, {"request": key, "by": person})
            return True

    def count_waiting(self) -> int:
        with self._pool.connection(timeout=2) as db:
            row = db.execute(
                "SELECT count(*) FROM requests WHERE state = 'waiting' AND expires > now()"
            ).fetchone()
            return row[0] if row else 0

    def waiting(self) -> list[Request]:
        with self._requests() as db:
            rows = db.execute(
                f"SELECT {_REQUEST}, s.agent, r.session, extract(epoch FROM r.expires)::float8"
                " FROM requests r JOIN sessions s ON s.id = r.session"
                " WHERE r.state = 'waiting' ORDER BY r.expires, r.id"
            )
            return [Request(*row) for row in rows]


class SessionLog:
    """The audit log of one session, as written by one gateway."""

    def __init__(self, database: Database, session: str, gateway: str) -> None:
        self._database, self._session, self._gateway = database, session, gateway

    def write(self, event: str, **fields: Any) -> None:
        """Every decision passes here, so this is where an outdated gateway finds out."""
        with self._database._pool.connection() as db:
            owned = db.execute(
                f"SELECT 1 FROM sessions WHERE id = %s AND gateway = %s AND {_LIVE} FOR UPDATE",
                (self._session, self._gateway),
            ).fetchone()
            if owned is None:
                raise SessionMoved
            _append(db, self._session, event, fields)


def _append(db: Connection, session: str, event: str, fields: dict[str, Any]) -> None:
    """The caller holds the lock on the session's row, so entries cannot overtake each other."""
    row = db.execute(
        "SELECT entry FROM audit WHERE session = %s ORDER BY n DESC LIMIT 1", (session,)
    ).fetchone()
    entry = entry_after(json.loads(row[0]) if row else None, event, fields)
    db.execute("INSERT INTO audit VALUES (%s, %s, %s)", (session, entry["n"], json.dumps(entry)))


def _key_hash(key: str) -> str:
    # The key is long and random, so a slow password hash would add nothing.
    return hashlib.sha256(key.encode()).hexdigest()
