"""The dashboard, where people answer held calls and look at what agents did.

A session token of an agent does not open anything here, so an agent cannot approve its own calls.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

import jwt
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .audit import AuditError, verify_lines
from .database import Database

_FILES = Path(__file__).parent / "dashboard"
_PAGES = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
_COOKIE = "sluice_person"
_AUDIENCE = "sluice-people"
_LIFETIME = 12 * 3600
_HEADERS = {
    # Held calls can contain hostile text. Even if some of it became markup, it could not run.
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

Handler = Callable[[Request, str], Awaitable[Any]]


class _Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status, self.message = status, message


def dashboard_routes(database: Database, secret: str) -> list[Route]:
    async def person_of(request: Request) -> str:
        try:
            claims = jwt.decode(
                request.cookies.get(_COOKIE, ""),
                secret,
                algorithms=["HS256"],
                audience=_AUDIENCE,
                options={"require": ["exp", "aud", "sub"]},
            )
        except jwt.InvalidTokenError:
            raise _Refused(401, "Sign in first.") from None
        # Removing a person has to work at once, not when their cookie runs out.
        if claims["sub"] not in await asyncio.to_thread(database.people.names):
            raise _Refused(401, "Sign in first.")
        return claims["sub"]

    def api(handler: Handler) -> Callable[[Request], Awaitable[Response]]:
        async def handle(request: Request) -> Response:
            try:
                # Another website can make a browser send a request, but not with this header.
                if "x-sluice" not in request.headers:
                    raise _Refused(403, "This request did not come from the dashboard.")
                return JSONResponse(
                    await handler(request, await person_of(request)), headers=_HEADERS
                )
            except _Refused as refused:
                return JSONResponse({"error": refused.message}, refused.status, _HEADERS)

        return handle

    async def page(request: Request) -> Response:
        name, kind = _PAGES[request.url.path]
        return Response((_FILES / name).read_text("utf-8"), headers=_HEADERS, media_type=kind)

    async def sign_in(request: Request) -> Response:
        key = (await _body(request)).get("key")
        name = isinstance(key, str) and await asyncio.to_thread(database.people.with_key, key)
        if "x-sluice" not in request.headers or not name:
            return JSONResponse({"error": "That key does not work."}, 401, _HEADERS)
        claims = {"sub": name, "aud": _AUDIENCE, "exp": int(time.time()) + _LIFETIME}
        response = JSONResponse({"name": name}, headers=_HEADERS)
        response.set_cookie(
            _COOKIE,
            jwt.encode(claims, secret, algorithm="HS256"),
            max_age=_LIFETIME,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
        return response

    async def sign_out(_request: Request) -> Response:
        response = JSONResponse({}, headers=_HEADERS)
        response.delete_cookie(_COOKIE, httponly=True, samesite="strict")
        return response

    async def who(_request: Request, person: str) -> dict[str, str]:
        return {"name": person}

    async def waiting(_request: Request, _person: str) -> list[dict[str, Any]]:
        def load() -> list[dict[str, Any]]:
            return [
                {
                    **asdict(request),
                    "arguments": json.loads(request.arguments),
                    **_why(database.log_lines(request.session), request.id),
                }
                for request in database.waiting()
            ]

        return await asyncio.to_thread(load)

    async def answer(request: Request, person: str) -> dict[str, bool]:
        approve = (await _body(request)).get("approve")
        if not isinstance(approve, bool):
            raise _Refused(400, "Say whether to approve.")
        key = request.path_params["request"]
        if not await asyncio.to_thread(database.answer, key, approve, person):
            raise _Refused(409, "It expired or was already answered.")
        return {"approved": approve}

    async def sessions(_request: Request, _person: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(database.recent_sessions)

    async def log(request: Request, _person: str) -> dict[str, Any]:
        lines = await asyncio.to_thread(database.log_lines, request.path_params["session"])
        if not lines:
            raise _Refused(404, "There is no such session.")
        try:
            verify_lines(lines)
            problem = ""
        except AuditError as error:
            problem = str(error)
        return {"entries": [json.loads(line) for line in lines], "problem": problem}

    return [
        *(Route(path, page) for path in _PAGES),
        Route("/api/sign-in", sign_in, methods=["POST"]),
        Route("/api/sign-out", sign_out, methods=["POST"]),
        Route("/api/who", api(who)),
        Route("/api/requests", api(waiting)),
        Route("/api/requests/{request}", api(answer), methods=["POST"]),
        Route("/api/sessions", api(sessions)),
        Route("/api/sessions/{session}/log", api(log)),
    ]


async def _body(request: Request) -> dict[str, Any]:
    try:
        body = json.loads(await request.body())
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _why(lines: list[str], request: str) -> dict[str, list[str]]:
    """Which arguments nobody trusted named, and which results made Sluice hold this call."""
    entries = (json.loads(line) for line in reversed(lines))
    held = next((e for e in entries if e["event"] == "held" and e["request"] == request), {})
    return {"unnamed": held.get("unnamed", []), "because_of": held.get("because_of", [])}
