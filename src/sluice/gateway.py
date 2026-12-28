"""An MCP server that stands in front of other MCP servers."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, closing
from pathlib import Path
from typing import Any

import mcp_types as types
from mcp import Client, StdioServerParameters
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .approvals import Approvals
from .audit import AuditLog
from .config import Config, ConfigError
from .engine import Decision, Session, Verdict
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

    def __init__(self, session: Session, approvals: Approvals, audit: AuditLog) -> None:
        self._id = uuid.uuid4().hex
        self._session, self._approvals, self._audit = session, approvals, audit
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
        refusal = self._review(name, arguments, self._session.decide(name, arguments))
        if refusal:
            return _error(refusal)
        client, tool = self._tools[name]
        try:
            result = await client.call_tool(tool.name, arguments)
        except Exception as error:  # one failing server must not end the whole session
            result = _error(f"The tool server failed: {error}")
        # Remembered before the model can see it. Error text comes from outside too.
        ref = self._session.record(name, arguments, _visible_text(result))
        self._audit.write("result", ref=ref, error=bool(result.is_error))
        return result

    def _review(self, name: str, arguments: dict[str, Any], decision: Decision) -> str | None:
        """Log what happens to a call. Returns what to tell the agent if it may not go ahead."""
        entry: dict[str, Any] = {"tool": name, "reason": decision.reason}
        if decision.arguments:
            entry["unnamed"] = decision.arguments
        if decision.sources:
            entry["because_of"] = decision.sources

        if decision.verdict is Verdict.BLOCK:
            self._audit.write("blocked", **entry)
            return f"Sluice blocked this call: {decision.reason}. Tell the user about it."
        if decision.verdict is Verdict.ASK:
            approval = self._approvals.use(self._id, name, arguments)
            if approval is None:
                request = self._approvals.hold(self._id, name, arguments, decision.reason)
                self._audit.write("held", request=request.id, state=request.state, **entry)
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
        self._audit.write("allowed", **entry)
        return None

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
async def open_gateway(config: Config, state: Path, task: str = "") -> AsyncIterator[Gateway]:
    """Start every upstream server and check that the labels fit the real tools.

    `state` is the folder for waiting approvals and the audit log.
    """
    started = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    log = state / "audit" / f"{started}-{uuid.uuid4().hex[:8]}.jsonl"
    async with AsyncExitStack() as stack:
        audit = stack.enter_context(closing(AuditLog(log)))
        gateway = Gateway(Session(config, task), Approvals(state), audit)
        for name, spec in config.servers.items():
            client = Client(StdioServerParameters(**spec.model_dump()))
            try:
                await stack.enter_async_context(client)
            except Exception as error:
                command = " ".join([spec.command, *spec.args])
                raise ConfigError(f"server {name!r} did not start: {command}") from error
            await gateway.add_upstream(name, client)
        config.check_against(gateway.schemas())
        yield gateway


async def serve(config: Config, state: Path, task: str) -> None:
    """Serve one agent over stdin and stdout until it disconnects."""
    async with open_gateway(config, state, task) as gateway, stdio_server() as (reader, writer):
        server = gateway.server()
        await server.run(reader, writer, server.create_initialization_options())
