"""Holds the passwords and keys of the tool servers, so that no agent ever sees one."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .config import ConfigError
from .leaks import variants

_REFERENCE = re.compile(r"\$\{(env|file):([^{}]+)\}")


class Keys:
    """Fills in `${env:NAME}` and `${file:/path}`, and remembers what it filled in."""

    def __init__(self) -> None:
        self._values: set[str] = set()

    def fill(self, text: str) -> str:
        if "${" in _REFERENCE.sub("", text):
            raise ConfigError(f"{text!r} is not understood: write ${{env:NAME}} or ${{file:/path}}")
        return _REFERENCE.sub(self._read, text)

    def _read(self, reference: re.Match[str]) -> str:
        source, name = reference.groups()
        try:
            value = os.environ[name] if source == "env" else Path(name).read_text(encoding="utf-8")
        except (KeyError, OSError, UnicodeDecodeError) as error:
            raise ConfigError(f"cannot read {reference.group()}") from error
        value = value.strip()  # files usually end with a newline
        if not value:
            raise ConfigError(f"{reference.group()} is empty")
        self._values.add(_compact(value))
        return value

    def shown_in(self, text: str) -> bool:
        """True if the text contains a key, as it is or in a common encoding."""
        if not self._values:
            return False
        return any(value in _compact(form) for form in variants(text) for value in self._values)


def _compact(text: str) -> str:
    return "".join(text.split()).casefold()
