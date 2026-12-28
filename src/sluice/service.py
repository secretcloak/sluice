"""One gateway for many agents, over HTTP.

The app that hosts an agent holds the agent's key. It opens a session with the user's request
and gets a session token back. Only the token goes to the MCP connection of the agent, so a
hijacked agent cannot open a clean session or change what the user asked for.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeVar

import jwt
import mcp_types as types
from psycopg import OperationalError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Config
from .database import Database, StoredSession
from .engine import Session
from .gateway import Gateway, SessionMoved, Tools, error_result, mcp_server
from .metrics import Metrics, same
from .people import dashboard_routes

MIN_SECRET = 32
_AUDIENCE = "sluice"
_MESSAGE_AUDIENCE = "sluice-message"
_ALGORITHM = "HS256"
_MAX_TEXT = 100_000


Answer = TypeVar("Answer")


class SessionOver(Exception):
    """The session has ended or expired."""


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
        self.metrics = Metrics(tools, database)
        self._name = uuid.uuid4().hex
        self._live: dict[str, _Live] = {}
        self._loading = asyncio.Lock()

    async def start(self, agent: str, task: str) -> dict[str, Any]:
        stored = await asyncio.to_thread(
            self._database.start_session, agent, task, self._name, self._lifetime
        )
        expires = int(time.time() + self._lifetime)
        self._remember(stored, expires, forgotten=False)
        token = self._sign({"sid": stored.id, "exp": expires, "aud": _AUDIENCE})
        return {"session": stored.id, "token": token, "expires": expires}

    async def end(self, key: str, agent: str) -> bool:
        ended = await asyncio.to_thread(self._database.end_session, key, agent)
        if ended:
            self._live.pop(key, None)
        return ended

    def read_token(self, token: str) -> dict[str, Any] | None:
        return self._read(token, _AUDIENCE, ["sid", "exp", "aud"])

    async def call(
        self, claims: dict[str, Any], name: str, arguments: dict[str, Any]
    ) -> types.CallToolResult:
        try:
            return await self._through(claims, lambda gateway: gateway.call(name, arguments))
        except SessionOver:
            return error_result("This session is over. The app has to start a new one.")
        except OperationalError:
            return error_result("Sluice cannot reach its database, so it did not make this call.")

    async def tell(self, claims: dict[str, Any], text: str) -> str:
        """Returns a signed label that says whether an outsider could have shaped this text."""
        clean = await self._through(claims, lambda gateway: gateway.tell(text))
        label = {"text": _digest(text), "clean": clean, "sid": claims["sid"]}
        expires = int(time.time() + self._lifetime)
        return self._sign({**label, "exp": expires, "aud": _MESSAGE_AUDIENCE})

    async def hear(self, claims: dict[str, Any], text: str, label: str) -> bool:
        """Text without a label of its own counts as written by an outsider."""
        found = self._read(label, _MESSAGE_AUDIENCE, ["text", "clean", "sid", "exp", "aud"])
        known = found is not None and found["text"] == _digest(text)
        clean = known and found["clean"] is True
        sender = found["sid"] if known else "unknown"
        await self._through(claims, lambda gateway: gateway.hear(text, clean, sender))
        return clean

    def _sign(self, claims: dict[str, Any]) -> str:
        return jwt.encode(claims, self._secret, algorithm=_ALGORITHM)

    def _read(self, token: str, audience: str, required: list[str]) -> dict[str, Any] | None:
        try:
            return jwt.decode(
                token,
                self._secret,
                algorithms=[_ALGORITHM],
                audience=audience,
                options={"require": required},
            )
        except jwt.InvalidTokenError:
            return None

    async def _through(
        self, claims: dict[str, Any], use: Callable[[Gateway], Awaitable[Answer]]
    ) -> Answer:
        """Let the gateway of this session do something."""
        for _ in range(3):
            gateway = await self._find(claims)
            if gateway is None:
                break
            try:
                return await use(gateway)
            except SessionMoved:  # nothing was called yet
                self._live.pop(claims["sid"], None)
        raise SessionOver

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
        log = self.metrics.log(self._database.log(stored.id, self._name))
        checked = self.metrics.checked
        gateway = Gateway(self._tools, session, self._database, log, stored.id, checked)
        self._live[stored.id] = _Live(gateway, expires)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _bearer(request: Request) -> str:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.casefold() == "bearer" else ""


def _refuse(status: int, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse({"error": message}, status, headers)


class _BadRequest(Exception):
    pass


async def _texts(request: Request, *names: str) -> list[str]:
    """These fields of a JSON body. A missing one is empty."""
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError as error:
        raise _BadRequest("the body must be JSON") from error
    found = [body.get(name, "") if isinstance(body, dict) else None for name in names]
    for name, text in zip(names, found, strict=True):
        if not isinstance(text, str) or len(text) > _MAX_TEXT or "\0" in text:
            raise _BadRequest(f"{name} must be text of at most {_MAX_TEXT} characters")
    return found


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
    metrics_key: str = "",
) -> Starlette:
    sessions = Sessions(config, tools, database, secret, lifetime)

    async def agent_of(request: Request) -> str | None:
        key = _bearer(request)
        return await asyncio.to_thread(database.agents.with_key, key) if key else None

    async def start(request: Request) -> Response:
        agent = await agent_of(request)
        if agent is None:
            return _refuse(401, "a valid agent key is needed")
        (task,) = await _texts(request, "task")
        return JSONResponse(await sessions.start(agent, task), 201)

    async def end(request: Request) -> Response:
        agent = await agent_of(request)
        if agent is None:
            return _refuse(401, "a valid agent key is needed")
        if not await sessions.end(request.path_params["session"], agent):
            return _refuse(404, "this agent has no such session")
        return Response(status_code=204)

    async def told(request: Request) -> Response:
        (text,) = await _texts(request, "text")
        return JSONResponse({"label": await sessions.tell(request.scope["sluice.claims"], text)})

    async def heard(request: Request) -> Response:
        text, label = await _texts(request, "text", "label")
        clean = await sessions.hear(request.scope["sluice.claims"], text, label)
        return JSONResponse({"clean": clean})

    async def health(_request: Request) -> Response:
        try:
            await asyncio.to_thread(database.ping)
        except Exception:
            return _refuse(503, "the database does not answer")
        return JSONResponse({"status": "ok"})

    async def alive(_request: Request) -> Response:
        """Says nothing about the database. Restarting Sluice would not repair that."""
        return JSONResponse({"status": "ok"})

    async def metrics(request: Request) -> Response:
        if not metrics_key:
            return _refuse(404, "set SLUICE_METRICS_KEY to turn this on")
        if not same(_bearer(request), metrics_key):
            return _refuse(401, "the metrics key is needed")
        content, kind = await asyncio.to_thread(sessions.metrics.page)
        return Response(content, headers={"Content-Type": kind})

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
            Route("/livez", alive),
            Route("/metrics", metrics),
            *dashboard_routes(database, secret),
            Route(
                "/v1/messages/told",
                _NeedsSession(request_response(told), sessions),
                methods=["POST"],
            ),
            Route(
                "/v1/messages/heard",
                _NeedsSession(request_response(heard), sessions),
                methods=["POST"],
            ),
            Route("/mcp", _NeedsSession(mcp_app, sessions)),
        ],
        exception_handlers={
            _BadRequest: lambda _request, error: _refuse(400, str(error)),
            OperationalError: lambda _request, _error: _refuse(503, "the database does not answer"),
            SessionOver: lambda _request, _error: _refuse(401, "the session is over"),
        },
        lifespan=lifespan,
    )
