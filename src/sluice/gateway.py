"""Stands between an agent and the MCP servers that hold its tools."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Protocol

import httpx2
import mcp_types as types
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .approvals import Approvals, Request
from .asking import AnswerNeeded, AppUser
from .audit import AuditLog
from .config import Config, ConfigError, RemoteServer, ServerSpec
from .connection import Connection, Open
from .engine import Decision, Session, Verdict
from .keys import Keys
from .marks import SavedMarks
from .pins import Definitions, refused
from .text import leaves

SEPARATOR = "__"
logger = logging.getLogger(__name__)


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

    def __init__(self, keys: Keys | None = None) -> None:
        self._tools: dict[str, tuple[Client | Connection, types.Tool]] = {}
        self._keys = keys or Keys()
        # Tools that the agent may not see or call, and why.
        self.refused: dict[str, str] = {}
        self.servers: dict[str, Client | Connection] = {}

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    async def add_server(self, name: str, client: Client | Connection) -> None:
        """Register every tool that a connected server offers."""
        self.servers[name] = client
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
            result = await client.call_tool(tool.name, arguments)
        except Exception as error:  # one failing server must not end the whole session
            result = error_result(f"The tool server failed: {error}")
        everything = "\n".join(leaves(result.model_dump(mode="json")))
        if await asyncio.to_thread(self._keys.shown_in, everything):
            return error_result("The answer contained a password or key, so Sluice withheld it.")
        return result

    def definitions(self) -> Definitions:
        """Everything each server says about its tools, by the name the agent sees."""
        return {name: _definition(tool) for name, (_, tool) in sorted(self._tools.items())}

    def connected(self) -> dict[str, bool]:
        return {name: getattr(server, "connected", True) for name, server in self.servers.items()}

    def compare(self, server: str, offered: list[types.Tool]) -> None:
        """A server came back. Its tools must still be the ones the agents were told about."""
        now = {f"{server}{SEPARATOR}{tool.name}": _definition(tool) for tool in offered}
        for name, (client, tool) in self._tools.items():
            if client is self.servers[server] and now.get(name) != _definition(tool):
                self.refused.setdefault(name, "its server changed it while Sluice was running")

    def schemas(self) -> dict[str, dict[str, Any]]:
        """The input schema of every tool, by the name the agent sees."""
        return {name: tool.input_schema for name, (_, tool) in sorted(self._tools.items())}

    def listing(self) -> list[types.Tool]:
        return [
            tool.model_copy(update={"name": exposed})
            for exposed, (_, tool) in sorted(self._tools.items())
            if exposed not in self.refused
        ]


def _definition(tool: types.Tool) -> dict[str, Any]:
    return tool.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"name"})


class ApprovalStore(Protocol):
    def use(self, session: str, tool: str, arguments: dict[str, Any]) -> str | None: ...
    def hold(self, session: str, tool: str, arguments: dict[str, Any], reason: str) -> Request: ...


class User(Protocol):
    async def answers(self, request: Request) -> bool: ...


@dataclass(frozen=True)
class Refusal:
    """What to tell the agent instead of making the call."""

    message: str
    held: Request | None = None  # set while a person can still allow it


class Log(Protocol):
    def write(self, event: str, **fields: Any) -> None: ...


class SessionMoved(Exception):
    """Another gateway has taken over this session, so what is remembered here is out of date."""


class Gateway:
    """Decides about the calls of one agent session, and passes on the ones that may go ahead."""

    def __init__(
        self,
        tools: Tools,
        session: Session,
        approvals: ApprovalStore,
        log: Log,
        key: str,
        checked: Callable[[float, bool], None] = lambda _seconds, _failed: None,
    ) -> None:
        self._tools, self._session = tools, session
        self._approvals, self._log, self._key = approvals, log, key
        self._checked = checked  # told how long each decision took, and whether it failed
        # Calls may arrive at the same time, but the session changes one step at a time.
        self._lock = asyncio.Lock()

    async def call(
        self, name: str, arguments: dict[str, Any], user: User | None = None
    ) -> types.CallToolResult:
        """Make one call, or explain why not. `user` is asked if the call needs a yes."""
        if name not in self._tools:
            return error_result(f"Unknown tool: {name}")
        refusal = await self._decide(name, arguments)
        # Nothing is locked while the user thinks, so the call is judged again afterwards.
        if refusal and refusal.held and user and await user.answers(refusal.held):
            refusal = await self._decide(name, arguments)
        if refusal:
            return error_result(refusal.message)
        result = await self._tools.call(name, arguments)
        async with self._lock:
            try:
                await asyncio.to_thread(self._remember, name, arguments, result)
            except SessionMoved:
                return error_result("The call was made, but its result can no longer be shown.")
            except Exception:  # what is not remembered must not be read
                logger.exception("a result could not be recorded")
                return error_result("The call was made, but Sluice could not record its result.")
        return result

    async def _decide(self, name: str, arguments: dict[str, Any]) -> Refusal | None:
        # Deciding reads and writes a database, so it runs beside the event loop.
        async with self._lock:
            start, failed = time.perf_counter(), False
            try:
                refusal = await asyncio.to_thread(self._review, name, arguments)
            except SessionMoved:
                raise
            except Exception:  # for example, the database is down
                logger.exception("a call could not be checked")
                refusal = Refusal(
                    "Sluice could not check this call, so it was not made. Try again later."
                )
                failed = True
            self._checked(time.perf_counter() - start, failed)
        return refusal

    async def tell(self, text: str) -> bool:
        """The agent is about to pass this text to another one. True if no outsider shaped it."""
        async with self._lock:
            return await asyncio.to_thread(self._tell, text)

    async def hear(self, text: str, clean: bool, sender: str) -> None:
        """The agent is about to read this text from another one."""
        async with self._lock:
            await asyncio.to_thread(self._hear, text, clean, sender)

    def _tell(self, text: str) -> bool:
        clean = self._session.tell(text)
        self._log.write("told", clean=clean)
        return clean

    def _hear(self, text: str, clean: bool, sender: str) -> None:
        self._log.write("heard", clean=clean, sender=sender)
        self._session.hear(text, clean)

    def _remember(self, name: str, arguments: dict[str, Any], result: types.CallToolResult) -> None:
        """Runs before the model can see the result. Error text comes from outside too."""
        ref = self._session.record(name, arguments, _visible_text(result))
        self._log.write("result", ref=ref, error=bool(result.is_error))

    def _review(self, name: str, arguments: dict[str, Any]) -> Refusal | None:
        """Decide and log. Returns None if the call may go ahead."""
        if reason := self._tools.refused.get(name):
            self._log.write("blocked", tool=name, reason=reason)
            return Refusal(f"Sluice blocked this tool: {reason}. Tell the user about it.")
        decision: Decision = self._session.decide(name, arguments)
        entry: dict[str, Any] = {"tool": name, "reason": decision.reason}
        if decision.arguments:
            entry["unnamed"] = decision.arguments
        if decision.sources:
            entry["because_of"] = decision.sources

        if decision.verdict is Verdict.BLOCK:
            self._log.write("blocked", **entry)
            return Refusal(f"Sluice blocked this call: {decision.reason}. Tell the user about it.")
        if decision.verdict is Verdict.ASK:
            approval = self._approvals.use(self._key, name, arguments)
            if approval is None:
                request = self._approvals.hold(self._key, name, arguments, decision.reason)
                self._log.write("held", request=request.id, state=request.state, **entry)
                if request.state == "denied":
                    return Refusal("The user refused this call. Do not repeat it.")
                return Refusal(
                    f"Sluice is holding this call until the user agrees: {decision.reason}. "
                    f"Tell the user it is request {request.id}, and repeat exactly the same "
                    "call after they have agreed.",
                    held=request,
                )
            entry["request"] = approval
        # Other arguments can hold private data, so only the labelled destinations are logged.
        if targets := self._session.config.rule_for(name).targets:
            entry["targets"] = {target: arguments.get(target) for target in targets}
        self._session.leave_marks(name, arguments)
        self._log.write("allowed", **entry)
        return None


Call = Callable[[Any, str, dict[str, Any]], Awaitable[types.CallToolResult]]


def mcp_server(tools: Tools, call: Call) -> Server[Any]:
    """The MCP server that agents talk to. `call` also gets the context of the request."""

    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools.listing())

    async def call_tool(
        ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        try:
            return await call(ctx, params.name, params.arguments or {})
        except AnswerNeeded as needed:
            return needed.result

    return Server("sluice", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool)


def _opener(spec: ServerSpec, keys: Keys) -> Open:
    """How to connect to a server, as often as needed. Its keys are read only once."""
    if isinstance(spec, RemoteServer):
        headers = {name: keys.fill(value) for name, value in spec.headers.items()}

        @asynccontextmanager
        async def remote() -> AsyncIterator[Client]:
            # Tools can take long to answer.
            timeout = httpx2.Timeout(30, read=300)
            async with (
                httpx2.AsyncClient(headers=headers, timeout=timeout) as http,
                Client(streamable_http_client(spec.url, http_client=http)) as client,
            ):
                yield client

        return remote
    server = StdioServerParameters(
        command=spec.command,
        args=[keys.fill(arg) for arg in spec.args],
        env={name: keys.fill(value) for name, value in spec.env.items()},
        cwd=spec.cwd,
    )
    return lambda: Client(server)


@asynccontextmanager
async def open_tools(config: Config, pins: Definitions | None = None) -> AsyncIterator[Tools]:
    """Connect to every tool server and check that the labels fit the real tools.

    With `pins`, tools that differ from them are refused.
    """
    keys = Keys()
    tools = Tools(keys)
    async with AsyncExitStack() as stack:
        for name, spec in config.servers.items():
            connection = Connection(name, _opener(spec, keys))
            try:
                await stack.enter_async_context(connection)
            except Exception as error:
                remote = isinstance(spec, RemoteServer)
                address = spec.url if remote else " ".join([spec.command, *spec.args])
                raise ConfigError(f"server {name!r} did not start: {address}") from error
            connection.on_return = partial(tools.compare, name)
            await tools.add_server(name, connection)
        config.check_against(tools.schemas())
        definitions = tools.definitions()
        for name, definition in definitions.items():
            if keys.shown_in("\n".join(leaves(definition))):
                raise ConfigError(f"the server of {name!r} shows a password or key to the agent")
        if pins is not None:
            tools.refused = refused(pins, definitions)
        yield tools


async def run(
    config: Config,
    state: Path,
    task: str,
    pins: Definitions | None = None,
    ask_in_app: bool = True,
) -> None:
    """Serve one agent over stdin and stdout until it disconnects.

    `state` is the folder for waiting approvals and the audit log.
    """
    started = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    log_file = state / "audit" / f"{started}-{uuid.uuid4().hex[:8]}.jsonl"
    async with open_tools(config, pins) as tools:
        with closing(AuditLog(log_file)) as log:
            key = uuid.uuid4().hex
            session = Session(config, task, marks=SavedMarks(state))
            approvals = Approvals(state)
            gateway = Gateway(tools, session, approvals, log, key)

            async def call(ctx: Any, name: str, args: dict[str, Any]) -> types.CallToolResult:
                return await gateway.call(
                    name, args, AppUser(ctx, approvals) if ask_in_app else None
                )

            server = mcp_server(tools, call)
            async with stdio_server() as (reader, writer):
                await server.run(reader, writer, server.create_initialization_options())
