"""The configuration file: which tool servers stand behind the gateway."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    # A misspelt key in a security setting must be an error, not a silent default.
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServerSpec(Strict):
    """How to start one tool server."""

    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: Path | None = None


class Config(Strict):
    servers: dict[str, ServerSpec] = Field(min_length=1)


def load_config(path: Path) -> Config:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return Config.model_validate(data or {})
