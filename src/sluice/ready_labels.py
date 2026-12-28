"""Labels that come with Sluice for tool servers that many people use.

They are matched by the package that the user starts, never by what a server says about itself.
A label only counts for a tool with exactly the arguments it was written for: a new version could
add one that saves a file or sends something out.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from pathlib import PurePath
from typing import Any

import yaml

# Programs that download a package and run it, and the registry they take it from.
_RUNNERS = {"npx": "npm", "bunx": "npm", "uvx": "pypi"}
_HARMLESS_FLAGS = {"-y", "--yes", "-q", "--quiet"}
# A version may follow the name. `name@npm:other` or `name@https://...` would be another package.
_NPM = re.compile(r"((?:@[\w.-]+/)?[\w.-]+)(?:@[\w.+-]+)?")
_PYPI = re.compile(r"([\w.-]+?)(?:(?:==|@)[\w.+-]+)?")


@dataclass(frozen=True)
class ReadyServer:
    """The labels for one package, and which version of it they were checked against."""

    package: str
    version: str
    tools: dict[str, dict[str, Any]]

    def label_for(self, tool: str, schema: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
        """The label and a remark for a person, or None if this is not the tool we know."""
        known = self.tools.get(tool)
        if known is None or set(schema.get("properties", {})) != set(known["arguments"]):
            return None
        label = {key: value for key, value in known.items() if key not in ("arguments", "note")}
        return label, known.get("note", "")


def package_of(server: dict[str, Any]) -> str | None:
    """The package that a server's command runs, such as "npm:@playwright/mcp"."""
    words = [str(server.get("command", "")), *server.get("args", [])]
    if _program(words[0]) == "cmd" and words[1:2] and words[1].casefold() == "/c":
        words = words[2:]  # how Windows has to start npx
    registry = _RUNNERS.get(_program(words[0])) if words else None
    rest = [word for word in words[1:] if word not in _HARMLESS_FLAGS]
    if registry is None or not rest:
        return None
    found = (_NPM if registry == "npm" else _PYPI).fullmatch(rest[0])
    # Any other flag could change what is run, so then the package is not known.
    if found is None or rest[0].startswith("-"):
        return None
    name = found[1]
    if registry == "pypi":
        name = re.sub(r"[-_.]+", "-", name).casefold()
    return f"{registry}:{name}"


def _program(command: str) -> str:
    name = PurePath(command.replace("\\", "/")).name.casefold()
    return re.sub(r"\.(exe|cmd)$", "", name)


@cache
def all_ready() -> dict[str, ReadyServer]:
    return {server.package: server for server in _load()}


def _load() -> Iterator[ReadyServer]:
    for file in (files(__package__) / "labels").iterdir():
        if file.name.endswith(".yaml"):
            yield ReadyServer(**yaml.safe_load(file.read_text(encoding="utf-8")))


def ready_for(server: dict[str, Any]) -> ReadyServer | None:
    return all_ready().get(package_of(server) or "")
