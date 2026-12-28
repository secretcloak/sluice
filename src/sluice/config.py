"""The configuration file: which tool servers stand behind the gateway, and what their tools do."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, model_validator

_THIS_MACHINE = ("localhost", "127.0.0.1", "::1")


class ConfigError(Exception):
    """The configuration does not fit the tools that the servers really offer."""


class Strict(BaseModel):
    # A misspelt key in a security setting must be an error, not a silent default.
    model_config = ConfigDict(extra="forbid", frozen=True)


class LocalServer(Strict):
    """A tool server that Sluice starts itself."""

    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: Path | None = None


class RemoteServer(Strict):
    """A tool server that already runs somewhere else."""

    url: str
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _keep_keys_off_open_networks(self) -> RemoteServer:
        url = urlsplit(self.url)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("url must start with https:// or http://")
        if self.headers and url.scheme == "http" and url.hostname not in _THIS_MACHINE:
            raise ValueError("headers can carry a key, so this url has to start with https://")
        return self


def _kind(server: Any) -> str:
    """Decides which of the two a server is, so that an error is only about that one."""
    remote = "url" in server if isinstance(server, dict) else isinstance(server, RemoteServer)
    return "remote" if remote else "local"


ServerSpec = Annotated[
    Annotated[LocalServer, Tag("local")] | Annotated[RemoteServer, Tag("remote")],
    Discriminator(_kind),
]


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
    # Arguments that turn a tool which only reads into one that acts, such as a file to save to.
    acts_with: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _only_a_reader_can_start_to_act(self) -> ToolRule:
        if self.acts_with and self.effect is not Effect.READ:
            raise ValueError("acts_with only makes sense together with effect: read")
        return self

    def only_reads(self, arguments: dict[str, Any]) -> bool:
        """Whether a call with these arguments changes nothing and sends nothing out."""
        # False and null mean the same as leaving the argument out. Anything else may count.
        given = [name for name in self.acts_with if arguments.get(name) not in (None, False)]
        return self.effect is Effect.READ and not given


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
            for target in (*(rule.targets or ()), *rule.acts_with):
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
