"""The configuration file: which tool servers stand behind the gateway, and what their tools do."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field


class ConfigError(Exception):
    """The configuration does not fit the tools that the servers really offer."""


class Strict(BaseModel):
    # A misspelt key in a security setting must be an error, not a silent default.
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServerSpec(Strict):
    """How to start one tool server."""

    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: Path | None = None


class Effect(StrEnum):
    READ = "read"  # changes nothing and sends nothing out
    ACT = "act"  # changes something, or sends data somewhere


class Output(StrEnum):
    TRUSTED = "trusted"  # only the user or their organisation can write this data
    OUTSIDER = "outsider"  # may contain text that someone else wrote


class ToolRule(Strict):
    """What one tool does. The defaults are the cautious answer for a tool nobody labelled."""

    effect: Effect = Effect.ACT
    output: Output = Output.OUTSIDER
    private: bool = False
    # The arguments that decide where an action lands: a recipient, an address, a file id.
    # None means every argument.
    targets: tuple[str, ...] | None = None


class Config(Strict):
    servers: dict[str, ServerSpec] = Field(min_length=1)
    tools: dict[str, ToolRule] = Field(default_factory=dict)
    # Destinations that are always fine, such as "*@office.example" or "https://docs.example/*".
    allow_targets: tuple[str, ...] = ()

    def rule_for(self, tool: str) -> ToolRule:
        return self.tools.get(tool, ToolRule())

    def check_against(self, schemas: dict[str, dict[str, Any]]) -> None:
        """Refuse labels that match nothing, because they protect nothing.

        `schemas` maps each tool that exists to its input schema.
        """
        for name, rule in self.tools.items():
            if name not in schemas:
                raise ConfigError(f"there is no tool called {name!r}")
            known = schemas[name].get("properties", {})
            for target in rule.targets or ():
                if target not in known:
                    raise ConfigError(f"{name!r} has no argument called {target!r}")


class _UniqueKeyLoader(yaml.SafeLoader):
    """YAML normally keeps the last of two equal keys, which could hide a stricter label."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"{key!r} is set twice", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep)


def load_config(path: Path) -> Config:
    # The loader is a SafeLoader, so it only builds plain data.
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    return Config.model_validate(data or {})
