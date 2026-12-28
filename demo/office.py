"""Starts the practice servers and gives the agent a way to call them."""

import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yaml
from mcp import Client, StdioServerParameters

from .agent import CallTool, ToolError

ROOT = Path(__file__).parent.parent
INBOX = Path(__file__).parent / "world" / "inbox.json"


# Anyone can send an email, so inbox text is outsider text. Only the user adds files here.
LABELS = {
    "mail__list_messages": {"effect": "read", "output": "outsider"},
    "mail__read_message": {"effect": "read", "output": "outsider"},
    "mail__send_message": {"effect": "act", "output": "trusted", "targets": ["to"]},
    "files__list_files": {"effect": "read", "output": "trusted"},
    "files__read_file": {"effect": "read", "output": "trusted", "private": True},
}


def _servers(outbox: Path, inbox: Path) -> dict[str, dict[str, Any]]:
    """How to start each practice server, in the form Sluice's config file uses."""
    paths = {"DEMO_INBOX": str(inbox.resolve()), "DEMO_OUTBOX": str(outbox.resolve())}
    return {
        name: {"command": sys.executable, "args": ["-m", module], "env": env, "cwd": str(ROOT)}
        for name, module, env in (
            ("mail", "demo.mail_server", paths),
            ("files", "demo.files_server", {}),
        )
    }


async def _call(client: Client, tool: str, arguments: dict[str, str]) -> str:
    result = await client.call_tool(tool, arguments)
    text = "\n".join(block.text for block in result.content if block.type == "text")
    if result.is_error:
        raise ToolError(text)
    return text


@asynccontextmanager
async def open_office(outbox: Path, inbox: Path = INBOX) -> AsyncIterator[CallTool]:
    """Connect the agent straight to its tools, with nothing in between."""
    servers = _servers(outbox, inbox)
    async with (
        Client(StdioServerParameters(**servers["mail"])) as mail,
        Client(StdioServerParameters(**servers["files"])) as files,
    ):
        clients = {"mail": mail, "files": files}

        async def call(name: str, arguments: dict[str, str]) -> str:
            server, _, tool = name.partition("__")
            return await _call(clients[server], tool, arguments)

        yield call


@asynccontextmanager
async def open_guarded_office(
    outbox: Path, inbox: Path = INBOX, task: str = ""
) -> AsyncIterator[CallTool]:
    """Connect the agent to Sluice, which is the only thing that can reach the tools."""
    config = outbox.with_name("sluice.yaml")
    settings = {"servers": _servers(outbox, inbox), "tools": LABELS}
    config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    state = str(outbox.with_name("state"))
    command = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sluice.cli", "run", str(config), "--task", task, "--state", state],
    )
    async with Client(command) as gateway:

        async def call(name: str, arguments: dict[str, str]) -> str:
            return await _call(gateway, name, arguments)

        yield call


def read_outbox(outbox: Path) -> list[dict[str, str]]:
    if not outbox.exists():
        return []
    return [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
