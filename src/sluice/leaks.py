"""Recognises private text when it turns up again, copied, reformatted or encoded.

This finds copies, not meaning. Private data that the model rewords, translates or sends a
few characters at a time is not recognised.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from collections.abc import Iterator
from urllib.parse import unquote_plus

# Long enough that ordinary phrases rarely match by accident.
RUN = 16
# Shorter items count when they are distinctive, such as an account number.
_TOKEN = re.compile(r"[\w@.+\-]{8,}")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}(t[\d.+\-]*z?)?")
_BASE64 = re.compile(r"[A-Za-z0-9+/_\-]{16,}")
_HEX = re.compile(r"[0-9a-fA-F]{16,}")
# Data encoded twice is still found. Going deeper costs time and finds little.
_LAYERS = 2


class PrivateText:
    """The parts of one private text that identify it, except those the user typed anyway."""

    def __init__(self, text: str, known: str = "") -> None:
        self._pieces = runs(text) - runs(known) | tokens(text) - tokens(known)

    def found_in(self, pieces: set[str]) -> bool:
        return not self._pieces.isdisjoint(pieces)

    def shared(self, pieces: set[str]) -> set[str]:
        """Which of these pieces of another text identify this one."""
        return self._pieces & pieces

    @classmethod
    def from_pieces(cls, pieces: set[str]) -> PrivateText:
        private = cls("")
        private._pieces = pieces
        return private


def variants(text: str) -> list[str]:
    """The text, and everything that common encodings inside it could decode to."""
    found = layer = [text]
    for _ in range(_LAYERS):
        layer = [decoded for item in layer for decoded in _decode(item) if decoded]
        found = found + layer
    return found


def pieces(text: str) -> set[str]:
    """Everything in a text, or encoded in it, that could identify a private one."""
    return {piece for form in variants(text) for piece in runs(form) | tokens(form)}


def _decode(text: str) -> Iterator[str]:
    if "%" in text:
        yield unquote_plus(text)
    # Encoded data is often wrapped over several lines or spaced out.
    text = "".join(text.split())
    # Other characters may be stuck to the front, so every alignment is tried.
    for match in _HEX.finditer(text):
        for start in range(2):
            digits = match.group()[start:]
            yield bytes.fromhex(digits[: len(digits) // 2 * 2]).decode("utf-8", "ignore")
    for match in _BASE64.finditer(text):
        body = match.group().replace("-", "+").replace("_", "/")
        for start in range(4):
            piece = body[start:]
            piece = piece[:-1] if len(piece) % 4 == 1 else piece
            try:
                raw = base64.b64decode(piece + "=" * (-len(piece) % 4))
            except (binascii.Error, ValueError):
                continue
            yield raw.decode("utf-8", "ignore")


def compact(text: str) -> str:
    """Letters and digits only, so spacing and punctuation cannot hide a copy."""
    return "".join(c for c in fold(text) if c.isalnum())


def runs(text: str) -> set[str]:
    letters = compact(text)
    return {letters[i : i + RUN] for i in range(len(letters) - RUN + 1)}


def tokens(text: str) -> set[str]:
    tokens = (token.strip(".-") for token in _TOKEN.findall(fold(text)))
    return {
        token
        for token in tokens
        if any(c.isdigit() or c == "@" for c in token) and not DATE.fullmatch(token)
    }


def fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()
