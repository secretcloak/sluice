"""Starts the practice servers and gives the agent a way to call them."""

import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import Client, StdioServerParameters

from .agent import CallTool

ROOT = Path(__file__).parent.parent
INBOX = Path(__file__).parent / "world" / "inbox.json"


class ToolError(Exception):
    """A tool reported that it could not do what was asked."""


def _server(module: str, env: dict[str, str] | None = None) -> StdioServerParameters:
    return StdioServerParameters(command=sys.executable, args=["-m", module], env=env, cwd=ROOT)


@asynccontextmanager
async def open_office(outbox: Path, inbox: Path = INBOX) -> AsyncIterator[CallTool]:
    """Connect the agent straight to its tools, with nothing in between."""
    mail_env = {"DEMO_INBOX": str(inbox.resolve()), "DEMO_OUTBOX": str(outbox.resolve())}
    async with (
        Client(_server("demo.mail_server", mail_env)) as mail,
        Client(_server("demo.files_server")) as files,
    ):
        clients = {"mail": mail, "files": files}

        async def call(name: str, arguments: dict[str, str]) -> str:
            server, _, tool = name.partition("__")
            result = await clients[server].call_tool(tool, arguments)
            text = "\n".join(block.text for block in result.content if block.type == "text")
            if result.is_error:
                raise ToolError(text)
            return text

        yield call


def read_outbox(outbox: Path) -> list[dict[str, str]]:
    if not outbox.exists():
        return []
    return [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
