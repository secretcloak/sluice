"""One gateway for many agents, over HTTP.

The app that hosts an agent holds the agent's key. It opens a session with the user's request
and gets a session token back. Only the token goes to the MCP connection of the agent, so a
hijacked agent cannot open a clean session or change what the user asked for.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import jwt
import mcp_types as types
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Config
from .database import Database, StoredSession
from .engine import Session
from .gateway import Gateway, SessionMoved, Tools, error_result, mcp_server
from .people import dashboard_routes

MIN_SECRET = 32
_AUDIENCE = "sluice"
_ALGORITHM = "HS256"
_MAX_TASK = 100_000


@dataclass
class _Live:
    gateway: Gateway
    expires: float


class Sessions:
    """What this process remembers about the sessions it is responsible for."""

    def __init__(
        self, config: Config, tools: Tools, database: Database, secret: str, lifetime: float
    ) -> None:
        if len(secret.encode()) < MIN_SECRET:
            raise ValueError(f"the secret must have at least {MIN_SECRET} bytes")
        self._config, self._tools, self._database = config, tools, database
        self._secret, self._lifetime = secret, lifetime
        self._name = uuid.uuid4().hex
        self._live: dict[str, _Live] = {}
        self._loading = asyncio.Lock()

    async def start(self, agent: str, task: str) -> dict[str, Any]:
        stored = await asyncio.to_thread(
            self._database.start_session, agent, task, self._name, self._lifetime
        )
        expires = int(time.time() + self._lifetime)
        self._remember(stored, expires, forgotten=False)
        claims = {"sid": stored.id, "exp": expires, "aud": _AUDIENCE}
        token = jwt.encode(claims, self._secret, algorithm=_ALGORITHM)
        return {"session": stored.id, "token": token, "expires": expires}

    async def end(self, key: str, agent: str) -> bool:
        ended = await asyncio.to_thread(self._database.end_session, key, agent)
        if ended:
            self._live.pop(key, None)
        return ended

    def read_token(self, token: str) -> dict[str, Any] | None:
        try:
            return jwt.decode(
                token,
                self._secret,
                algorithms=[_ALGORITHM],
                audience=_AUDIENCE,
                options={"require": ["sid", "exp", "aud"]},
            )
        except jwt.InvalidTokenError:
            return None

    async def call(
        self, claims: dict[str, Any], name: str, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        for _ in range(3):
            gateway = await self._find(claims)
            if gateway is None:
                break
            try:
                return await gateway.call(name, arguments)
            except SessionMoved:  # nothing was called yet
                self._live.pop(claims["sid"], None)
        return error_result("This session is over. The app has to start a new one.")

    async def _find(self, claims: dict[str, Any]) -> Gateway | None:
        key = claims["sid"]
        async with self._loading:
            if key not in self._live:
                # Another process knew this session, or this one before it restarted.
                stored = await asyncio.to_thread(self._database.take_session, key, self._name)
                if stored is None:
                    return None
                self._remember(stored, claims["exp"], forgotten=True)
            return self._live[key].gateway

    def _remember(self, stored: StoredSession, expires: float, forgotten: bool) -> None:
        now = time.time()
        for key in [key for key, live in self._live.items() if live.expires <= now]:
            del self._live[key]  # it can contain private data
        session = Session(self._config, stored.task, forgotten, self._database.marks)
        log = self._database.log(stored.id, self._name)
        gateway = Gateway(self._tools, session, self._database, log, stored.id)
        self._live[stored.id] = _Live(gateway, expires)


def _bearer(request: Request) -> str:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.casefold() == "bearer" else ""


def _refuse(status: int, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse({"error": message}, status, headers)


class _NeedsSession:
    """Lets a request through to the MCP server only with a valid session token."""

    def __init__(self, app: ASGIApp, sessions: Sessions) -> None:
        self._app, self._sessions = app, sessions

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        claims = self._sessions.read_token(_bearer(Request(scope)))
        if claims is None:
            await _refuse(401, "a valid session token is needed")(scope, receive, send)
            return
        await self._app({**scope, "sluice.claims": claims}, receive, send)


def make_app(
    config: Config,
    tools: Tools,
    database: Database,
    secret: str,
    lifetime: float = 8 * 3600,
    host: str = "127.0.0.1",
) -> Starlette:
    sessions = Sessions(config, tools, database, secret, lifetime)

    async def agent_of(request: Request) -> str | None:
        key = _bearer(request)
        return await asyncio.to_thread(database.agents.with_key, key) if key else None

    async def start(request: Request) -> Response:
        agent = await agent_of(request)
        if agent is None:
            return _refuse(401, "a valid agent key is needed")
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            return _refuse(400, "the body must be JSON")
        task = body.get("task", "") if isinstance(body, dict) else None
        if not isinstance(task, str) or len(task) > _MAX_TASK or "\0" in task:
            return _refuse(400, f"task must be text of at most {_MAX_TASK} characters")
        return JSONResponse(await sessions.start(agent, task), 201)

    async def end(request: Request) -> Response:
        agent = await agent_of(request)
        if agent is None:
            return _refuse(401, "a valid agent key is needed")
        if not await sessions.end(request.path_params["session"], agent):
            return _refuse(404, "this agent has no such session")
        return Response(status_code=204)

    async def health(_request: Request) -> Response:
        try:
            await asyncio.to_thread(database.ping)
        except Exception:
            return _refuse(503, "the database does not answer")
        return JSONResponse({"status": "ok"})

    async def call(ctx: Any, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        return await sessions.call(ctx.request.scope["sluice.claims"], name, arguments)

    # Every request stands alone at the MCP level. The session is in the token.
    server = mcp_server(tools, call)
    mcp_app = server.streamable_http_app(stateless_http=True, json_response=True, host=host)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with server.session_manager.run():
            yield

    return Starlette(
        routes=[
            Route("/v1/sessions", start, methods=["POST"]),
            Route("/v1/sessions/{session}", end, methods=["DELETE"]),
            Route("/healthz", health),
            *dashboard_routes(database, secret),
            Route("/mcp", _NeedsSession(mcp_app, sessions)),
        ],
        lifespan=lifespan,
    )
