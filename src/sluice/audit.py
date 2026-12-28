"""A log of every decision, in which each entry commits to the one before it."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_START = "0" * 64
LAST_EVENT = "ended"


class AuditError(Exception):
    """A log file is damaged or was changed."""


def entry_after(
    previous: dict[str, Any] | None, event: str, fields: dict[str, Any]
) -> dict[str, Any]:
    """The next entry of a log, given its last one."""
    entry = {
        "n": previous["n"] + 1 if previous else 0,
        "time": round(time.time(), 3),
        "event": event,
        **fields,
        "previous": previous["hash"] if previous else _START,
    }
    return {**entry, "hash": _digest(entry)}


class AuditLog:
    """Writes one new file per session, so two gateways never write to the same chain."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND
        self._file = os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8")
        self._last: dict[str, Any] | None = None

    def write(self, event: str, **fields: Any) -> None:
        """Returns once the entry is on disk. An error here must stop the call it is about."""
        entry = entry_after(self._last, event, fields)
        self._file.write(json.dumps(entry) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())
        self._last = entry

    def close(self) -> None:
        try:
            self.write(LAST_EVENT)
        finally:
            self._file.close()


@dataclass(frozen=True)
class Checked:
    entries: int
    last_hash: str
    # Without the closing entry, the gateway crashed, is still running, or lines were cut off.
    complete: bool


def verify(path: Path) -> Checked:
    """Check a log file."""
    return verify_lines(path.read_text(encoding="utf-8").splitlines())


def verify_lines(lines: Iterable[str]) -> Checked:
    """Check that no entry was changed, moved or removed from the start or the middle.

    Someone who can write the log can also rebuild the whole chain. To rule that out, keep
    the last hash somewhere they cannot reach.
    """
    previous, event, count = _START, "", 0
    for count, line in enumerate(lines, start=1):
        try:
            entry = json.loads(line)
            intact = (entry["n"], entry["previous"], entry["hash"]) == (
                count - 1,
                previous,
                _digest(entry),
            )
            previous, event = entry["hash"], entry["event"]
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise AuditError(f"line {count} is not a log entry") from error
        if not intact:
            raise AuditError(f"line {count} does not follow from the line before it")
    return Checked(count, previous, event == LAST_EVENT)


def _digest(entry: dict[str, Any]) -> str:
    body = {key: value for key, value in entry.items() if key != "hash"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()
