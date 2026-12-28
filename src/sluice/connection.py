"""Keeps the connection to one tool server, and makes a new one when it is lost.

The connection lives in a task of its own. The MCP library cancels the task that owns a
connection when the server goes away, and that must not be a task that anybody else needs.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import mcp_types as types
from mcp import Client
from mcp.shared.exceptions import ConnectionClosedError, MCPError

logger = logging.getLogger(__name__)

Open = Callable[[], AbstractAsyncContextManager[Client]]


class NotConnected(Exception):
    """The tool server cannot be reached right now."""


class Connection:
    """Works like a connected client. Entering it fails if the first connection does."""

    def __init__(self, name: str, open: Open, longest_wait: float = 60) -> None:
        self._name, self._open, self._longest_wait = name, open, longest_wait
        self._client: Client | None = None
        self._tools: list[types.Tool] = []
        self._lost = asyncio.Event()
        self._stop = asyncio.Event()
        # Told what the server offers each time it comes back, because that may have changed.
        self.on_return: Callable[[list[types.Tool]], None] = lambda _tools: None

    @property
    def connected(self) -> bool:
        return self._client is not None and not self._lost.is_set()

    async def __aenter__(self) -> Connection:
        first: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._keep(first))
        try:
            await first
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        self._stop.set()
        self._lost.set()
        await asyncio.wait([self._task], timeout=10)
        self._task.cancel()

    async def _keep(self, first: asyncio.Future[None]) -> None:
        wait = min(1.0, self._longest_wait)
        while not self._stop.is_set():
            problem: BaseException | None = None
            self._lost = asyncio.Event()
            try:
                async with self._open() as client:
                    self._tools = await _all_tools(client)
                    if first.done():
                        self.on_return(self._tools)
                        logger.warning("tool server %r is back", self._name)
                    self._client = client
                    if not first.done():
                        first.set_result(None)
                    wait = min(1.0, self._longest_wait)
                    await self._lost.wait()
            except asyncio.CancelledError as error:
                if asyncio.current_task().cancelling():
                    raise
                problem = error  # the library cancelled what was inside the connection
            except Exception as error:
                problem = error
            finally:
                self._client = None
                self._lost.set()
            if not first.done():
                first.set_exception(problem or NotConnected("the server closed the connection"))
                return
            if self._stop.is_set():
                return
            logger.warning("tool server %r is gone, trying again in %.0f s", self._name, wait)
            try:
                await asyncio.wait_for(self._stop.wait(), wait)
            except TimeoutError:
                wait = min(wait * 2, self._longest_wait)

    async def list_tools(self, cursor: str | None = None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=self._tools)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        client, lost = self._client, self._lost
        if client is None or lost.is_set():
            raise NotConnected("it is not connected, and Sluice keeps trying to reach it")
        call = asyncio.ensure_future(client.call_tool(name, arguments))
        gone = asyncio.ensure_future(lost.wait())
        try:
            await asyncio.wait([call, gone], return_when=asyncio.FIRST_COMPLETED)
            if not call.done():
                raise NotConnected("the connection was lost, so the call may have been made or not")
            return call.result()
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            lost.set()
            raise NotConnected("the connection was lost during the call") from None
        except ConnectionClosedError:
            lost.set()
            raise
        except MCPError:  # an answer from the server, unless it no longer knows this connection
            if not await self._alive(client):
                lost.set()
            raise
        except Exception:
            lost.set()
            raise
        finally:
            gone.cancel()
            call.cancel()

    async def _alive(self, client: Client) -> bool:
        try:
            await asyncio.wait_for(client.list_tools(), 10)
        except Exception:
            return False
        return True


async def _all_tools(client: Client) -> list[types.Tool]:
    tools: list[types.Tool] = []
    cursor = None
    while True:
        page = await client.list_tools(cursor=cursor)
        tools += page.tools
        cursor = page.next_cursor
        if not cursor:
            return tools
