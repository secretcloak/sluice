"""Stands between an agent and the MCP servers that hold its tools."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from pathlib import Path
from typing import Any, Protocol

import mcp_types as types
from mcp import Client, StdioServerParameters
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .approvals import Approvals, Request
from .audit import AuditLog
from .config import Config, ConfigError
from .engine import Decision, Session, Verdict
from .text import leaves

SEPARATOR = "__"


def error_result(message: str) -> types.CallToolResult:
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


class Tools:
    """The tools of every upstream server, renamed to `<server>__<tool>`."""

    def __init__(self) -> None:
        self._tools: dict[str, tuple[Client, types.Tool]] = {}

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    async def add_server(self, name: str, client: Client) -> None:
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
        client, tool = self._tools[name]
        try:
            return await client.call_tool(tool.name, arguments)
        except Exception as error:  # one failing server must not end the whole session
            return error_result(f"The tool server failed: {error}")

    def schemas(self) -> dict[str, dict[str, Any]]:
        """The input schema of every tool, by the name the agent sees."""
        return {name: tool.input_schema for name, (_, tool) in sorted(self._tools.items())}

    def listing(self) -> list[types.Tool]:
        return [
            tool.model_copy(update={"name": exposed})
            for exposed, (_, tool) in sorted(self._tools.items())
        ]


class ApprovalStore(Protocol):
    def use(self, session: str, tool: str, arguments: dict[str, Any]) -> str | None: ...
    def hold(self, session: str, tool: str, arguments: dict[str, Any], reason: str) -> Request: ...


class Log(Protocol):
    def write(self, event: str, **fields: Any) -> None: ...


class SessionMoved(Exception):
    """Another gateway has taken over this session, so what is remembered here is out of date."""


class Gateway:
    """Decides about the calls of one agent session, and passes on the ones that may go ahead."""

    def __init__(
        self, tools: Tools, session: Session, approvals: ApprovalStore, log: Log, key: str
    ) -> None:
        self._tools, self._session = tools, session
        self._approvals, self._log, self._key = approvals, log, key
        # Calls may arrive at the same time, but the session changes one step at a time.
        self._lock = asyncio.Lock()

    async def call(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        if name not in self._tools:
            return error_result(f"Unknown tool: {name}")
        # Deciding reads and writes a database, so it runs beside the event loop.
        async with self._lock:
            refusal = await asyncio.to_thread(self._review, name, arguments)
        if refusal:
            return error_result(refusal)
        result = await self._tools.call(name, arguments)
        async with self._lock:
            try:
                await asyncio.to_thread(self._remember, name, arguments, result)
            except SessionMoved:
                return error_result("The call was made, but its result can no longer be shown.")
        return result

    def _remember(self, name: str, arguments: dict[str, Any], result: types.CallToolResult) -> None:
        """Runs before the model can see the result. Error text comes from outside too."""
        ref = self._session.record(name, arguments, _visible_text(result))
        self._log.write("result", ref=ref, error=bool(result.is_error))

    def _review(self, name: str, arguments: dict[str, Any]) -> str | None:
        """Decide and log. Returns what to tell the agent if the call may not go ahead."""
        decision: Decision = self._session.decide(name, arguments)
        entry: dict[str, Any] = {"tool": name, "reason": decision.reason}
        if decision.arguments:
            entry["unnamed"] = decision.arguments
        if decision.sources:
            entry["because_of"] = decision.sources

        if decision.verdict is Verdict.BLOCK:
            self._log.write("blocked", **entry)
            return f"Sluice blocked this call: {decision.reason}. Tell the user about it."
        if decision.verdict is Verdict.ASK:
            approval = self._approvals.use(self._key, name, arguments)
            if approval is None:
                request = self._approvals.hold(self._key, name, arguments, decision.reason)
                self._log.write("held", request=request.id, state=request.state, **entry)
                if request.state == "denied":
                    return "The user refused this call. Do not repeat it."
                return (
                    f"Sluice is holding this call until the user agrees: {decision.reason}. "
                    f"Tell the user it is request {request.id}, and repeat exactly the same "
                    "call after they have agreed."
                )
            entry["request"] = approval
        # Other arguments can hold private data, so only the labelled destinations are logged.
        if targets := self._session.config.rule_for(name).targets:
            entry["targets"] = {target: arguments.get(target) for target in targets}
        self._log.write("allowed", **entry)
        return None


Call = Callable[[Any, str, dict[str, Any]], Awaitable[types.CallToolResult]]


def mcp_server(tools: Tools, call: Call) -> Server[Any]:
    """The MCP server that agents talk to. `call` also gets the context of the request."""

    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools.listing())

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        return await call(ctx, params.name, params.arguments or {})

    return Server("sluice", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool)


@asynccontextmanager
async def open_tools(config: Config) -> AsyncIterator[Tools]:
    """Start every upstream server and check that the labels fit the real tools."""
    tools = Tools()
    async with AsyncExitStack() as stack:
        for name, spec in config.servers.items():
            client = Client(StdioServerParameters(**spec.model_dump()))
            try:
                await stack.enter_async_context(client)
            except Exception as error:
                command = " ".join([spec.command, *spec.args])
                raise ConfigError(f"server {name!r} did not start: {command}") from error
            await tools.add_server(name, client)
        config.check_against(tools.schemas())
        yield tools


async def run(config: Config, state: Path, task: str) -> None:
    """Serve one agent over stdin and stdout until it disconnects.

    `state` is the folder for waiting approvals and the audit log.
    """
    started = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    log_file = state / "audit" / f"{started}-{uuid.uuid4().hex[:8]}.jsonl"
    async with open_tools(config) as tools:
        with closing(AuditLog(log_file)) as log:
            key = uuid.uuid4().hex
            gateway = Gateway(tools, Session(config, task), Approvals(state), log, key)
            server = mcp_server(tools, lambda _ctx, name, args: gateway.call(name, args))
            async with stdio_server() as (reader, writer):
                await server.run(reader, writer, server.create_initialization_options())
