"""An MCP server that stands in front of other MCP servers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import mcp_types as types
from mcp import Client, StdioServerParameters
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .config import Config
from .engine import Session, Verdict
from .text import leaves

SEPARATOR = "__"


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)], is_error=True
    )


def _visible_text(result: types.CallToolResult) -> str:
    """Everything in a result that the model could read."""
    parts = [
        block.text
        if isinstance(block, types.TextContent)
        else "\n".join(leaves(block.model_dump(mode="json")))
        for block in result.content
    ]
    return "\n".join([*parts, *leaves(result.structured_content)])


class Gateway:
    """Offers the tools of every upstream server, renamed to `<server>__<tool>`.

    One gateway serves one agent session, because decisions depend on what was read before.
    """

    def __init__(self, session: Session) -> None:
        self._session = session
        self._tools: dict[str, tuple[Client, types.Tool]] = {}

    async def add_upstream(self, name: str, client: Client) -> None:
        """Register every tool that a connected server offers."""
        cursor = None
        while True:
            page = await client.list_tools(cursor=cursor)
            for tool in page.tools:
                exposed = f"{name}{SEPARATOR}{tool.name}"
                if exposed in self._tools:
                    raise ValueError(f"two tools would both be called {exposed!r}")
                self._tools[exposed] = (client, tool)
            cursor = page.next_cursor
            if not cursor:
                return

    async def call(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        if name not in self._tools:
            return _error(f"Unknown tool: {name}")
        decision = self._session.decide(name, arguments)
        if decision.verdict is not Verdict.ALLOW:
            return _error(f"Sluice stopped this call: {decision.reason}. Tell the user about it.")
        client, tool = self._tools[name]
        try:
            result = await client.call_tool(tool.name, arguments)
        except Exception as error:  # one failing server must not end the whole session
            result = _error(f"The tool server failed: {error}")
        # Remembered before the model can see it. Error text comes from outside too.
        self._session.record(name, arguments, _visible_text(result))
        return result

    def schemas(self) -> dict[str, dict[str, Any]]:
        """The input schema of every tool, by the name the agent sees."""
        return {name: tool.input_schema for name, (_, tool) in sorted(self._tools.items())}

    def server(self) -> Server[Any]:
        """The MCP server that the agent talks to."""

        async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
            tools = [
                tool.model_copy(update={"name": exposed})
                for exposed, (_, tool) in sorted(self._tools.items())
            ]
            return types.ListToolsResult(tools=tools)

        async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            return await self.call(params.name, params.arguments or {})

        return Server(
            "sluice", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool
        )


@asynccontextmanager
async def open_gateway(config: Config, task: str = "") -> AsyncIterator[Gateway]:
    """Start every upstream server and check that the labels fit the real tools."""
    gateway = Gateway(Session(config, task))
    async with AsyncExitStack() as stack:
        for name, spec in config.servers.items():
            client = Client(StdioServerParameters(**spec.model_dump()))
            await gateway.add_upstream(name, await stack.enter_async_context(client))
        config.check_against(gateway.schemas())
        yield gateway


async def serve(config: Config, task: str) -> None:
    """Serve one agent over stdin and stdout until it disconnects."""
    async with open_gateway(config, task) as gateway, stdio_server() as (reader, writer):
        server = gateway.server()
        await server.run(reader, writer, server.create_initialization_options())
