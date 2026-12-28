"""A log of every decision, in which each entry commits to the one before it."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_START = "0" * 64
_LAST_EVENT = "ended"


class AuditError(Exception):
    """A log file is damaged or was changed."""


class AuditLog:
    """Writes one new file per session, so two gateways never write to the same chain."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND
        self._file = os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8")
        self._previous, self._count = _START, 0

    def write(self, event: str, **fields: Any) -> None:
        """Returns once the entry is on disk. An error here must stop the call it is about."""
        entry = {
            "n": self._count,
            "time": round(time.time(), 3),
            "event": event,
            **fields,
            "previous": self._previous,
        }
        entry["hash"] = _digest(entry)
        self._file.write(json.dumps(entry) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())
        self._previous, self._count = entry["hash"], self._count + 1

    def close(self) -> None:
        try:
            self.write(_LAST_EVENT)
        finally:
            self._file.close()


@dataclass(frozen=True)
class Checked:
    entries: int
    last_hash: str
    # Without the closing entry, the gateway crashed, is still running, or lines were cut off.
    complete: bool


def verify(path: Path) -> Checked:
    """Check that no entry was changed, moved or removed from the start or the middle.

    Someone who can write the file can also rebuild the whole chain. To rule that out, keep
    the last hash somewhere they cannot reach.
    """
    previous, event, count = _START, "", 0
    for count, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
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
    return Checked(count, previous, event == _LAST_EVENT)


def _digest(entry: dict[str, Any]) -> str:
    body = {key: value for key, value in entry.items() if key != "hash"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()
