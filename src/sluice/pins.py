"""Remembers how each tool looked when a person accepted it.

A tool server can change what its tools claim to do after somebody trusted them. The agent reads
those descriptions, so a changed one can carry orders. The pins are kept in a file beside the
configuration, where a change shows up in review.
"""

from __future__ import annotations

import difflib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .config import ConfigError

Definitions = dict[str, dict[str, Any]]


def pin_file(config: Path) -> Path:
    return config.with_suffix(".lock")


def load_pins(path: Path) -> Definitions | None:
    """The accepted tools, or None if nobody has pinned any."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        return dict(json.loads(text)["tools"])
    except (ValueError, KeyError, TypeError) as error:
        # Carrying on without pins would switch the protection off.
        raise ConfigError(f"{path} is damaged") from error


def save_pins(path: Path, tools: Definitions) -> None:
    path.write_text(_pretty({"tools": tools}) + "\n", encoding="utf-8")


def refused(pins: Definitions, tools: Definitions) -> dict[str, str]:
    """The tools that no person accepted in their present form, and why."""
    return {
        name: "its server changed it after a person accepted it"
        if name in pins
        else "it is new, and no person has accepted it"
        for name, tool in tools.items()
        if pins.get(name) != tool
    }


def differences(pins: Definitions, tools: Definitions) -> Iterator[str]:
    """What a person has to read before accepting, tool by tool."""
    for name in sorted(pins.keys() | tools.keys()):
        if pins.get(name) == tools.get(name):
            continue
        state = "new" if name not in pins else "gone" if name not in tools else "changed"
        before, after = (_lines(side.get(name)) for side in (pins, tools))
        diff = list(difflib.unified_diff(before, after, lineterm=""))[3:]
        yield "\n".join([f"{name} ({state})", *diff])


def _lines(tool: dict[str, Any] | None) -> list[str]:
    return _pretty(tool).splitlines() if tool is not None else []


def _pretty(value: Any) -> str:
    # Only ASCII comes out, so invisible characters in a description cannot hide.
    return json.dumps(value, indent=2, sort_keys=True)
