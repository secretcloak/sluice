"""Remembers what outsiders wrote after an agent has saved it somewhere.

A session that read an outsider's text may save it: in a note, a calendar entry, a message to a
colleague. When a later session reads that note with a trusted tool, it is still the outsider's
text. So Sluice keeps fingerprints of what such a session writes, and looks for them in everything
that trusted tools return later. It does the same for copies of private data.

Only fingerprints are kept, never the text. They follow the text wherever it goes, so it does not
matter which tool saved it and which one reads it.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from hashlib import blake2b
from pathlib import Path
from typing import Protocol
from zlib import crc32

from .leaks import DATE, RUN, fold, runs, tokens
from .text import normalise

# Of every WINDOW neighbouring pieces of RUN characters, one is kept. Both sides pick the same one,
# so a copy is found when about RUN + WINDOW - 1 letters and digits in a row are the same.
WINDOW = 8
_WORD = re.compile(r"[\w@.+\-]{3,}")
_MAX_NAME = 200
_MAX_WORD = 64


class Marks(Protocol):
    def add(self, prints: set[int]) -> None: ...
    def known(self, prints: set[int]) -> set[int]:
        """Which of these were left before."""
        ...


class MemoryMarks:
    """Marks that end with the process."""

    def __init__(self) -> None:
        self._prints: set[int] = set()

    def add(self, prints: set[int]) -> None:
        self._prints |= prints

    def known(self, prints: set[int]) -> set[int]:
        return self._prints & prints


class SavedMarks:
    """Marks in a file, shared by all sessions that use the same state folder."""

    def __init__(self, state: Path) -> None:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._path = state / "marks.db"
        self._path.touch(mode=0o600)
        with self._open() as db:
            db.execute("CREATE TABLE IF NOT EXISTS marks (print INTEGER PRIMARY KEY)")

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path, timeout=10)) as db, db:
            yield db

    def add(self, prints: set[int]) -> None:
        with self._open() as db:
            db.executemany("INSERT OR IGNORE INTO marks VALUES (?)", ((p,) for p in prints))

    def known(self, prints: set[int]) -> set[int]:
        with self._open() as db:
            found = db.execute(
                "SELECT print FROM marks WHERE print IN (SELECT value FROM json_each(?))",
                (json.dumps(list(prints)),),
            )
            return {row[0] for row in found}


def text_prints(text: str, known: str = "") -> set[int]:
    """Prints of the sentences in a text. `known` is what trusted sources said anyway."""
    found = {_print("text", piece) for piece in samples(text, sentences=True) - runs(known)}
    # "Pay Eve today" is too short for a sample, but it can still be recognised as a whole.
    whole = normalise(text)
    if len(whole) <= _MAX_NAME and whole not in known and (" " in whole[whole.find(" ") + 1 :]):
        found.add(_print("whole", whole))
    return found


def name_prints(values: Iterable[str], known: str = "") -> set[int]:
    """Prints of everything in these values that could name a destination."""
    found = set()
    for value in values:
        found |= _words(value)
        if len(value) <= _MAX_NAME:
            found.add(normalise(value))
    return {_print("name", name) for name in found - _words(known)}


def private_prints(text: str) -> dict[int, str]:
    """Prints of the parts by which a copy of this text is recognised, with those parts."""
    return {_print("private", piece): piece for piece in samples(text) | tokens(text)}


def samples(text: str, sentences: bool = False) -> set[str]:
    """Pieces of a text that are also picked when it turns up inside a longer one.

    With `sentences`, a piece has to reach over three words. Otherwise one long address in a note
    would make every list with that address look like a copy of the note.
    """
    letters, word_of, whole = [], [], []
    for number, word in enumerate(fold(text).split()):
        # Some languages put no spaces between words, and encoded text has none either.
        sentence = not word.isascii() or len(word) > _MAX_WORD
        for letter in filter(str.isalnum, word):
            letters.append(letter)
            word_of.append(number)
            whole.append(sentence)
    joined = "".join(letters)
    # Any fixed order will do. This one is quick, and unrelated to what the text says.
    order = []
    for i in range(len(joined) - RUN + 1):
        piece = joined[i : i + RUN]
        skip = sentences and not whole[i] and word_of[i + RUN - 1] - word_of[i] < 2
        order.append((skip, crc32(piece.encode("utf-8", "surrogatepass")), piece))
    if not order:
        return set()
    picked, best = set(), -1
    for end in range(min(WINDOW, len(order)) - 1, len(order)):
        start = max(0, end - WINDOW + 1)
        if best < start:
            best = min(range(start, end + 1), key=order.__getitem__)
        elif order[end] < order[best]:
            best = end
        picked.add(order[best])
    return {piece for skip, _, piece in picked if not skip}


def _words(text: str) -> set[str]:
    """The distinctive words: addresses, domains, file names and numbers."""
    words = (word.strip(".-") for word in _WORD.findall(normalise(text)))
    return {
        word
        for word in words
        if any(c.isdigit() or c in "@." for c in word) and not DATE.fullmatch(word)
    }


def _print(kind: str, part: str) -> int:
    digest = blake2b(f"{kind}:{part}".encode("utf-8", "surrogatepass"), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)  # what SQLite and PostgreSQL can store
