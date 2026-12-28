"""How much time does Sluice add to a call?

    uv run python benchmark/speed.py

It times the decision engine on sessions of growing size. With SLUICE_TEST_DATABASE set, it also
times whole calls through the shared service, with and without Sluice. That database gets a
schema called sluice_speed, which is removed at the end.
"""

import asyncio
import logging
import os
import random
import statistics
import string
import tempfile
import threading
import time
from pathlib import Path

import httpx2
import uvicorn
from mcp import Client
from mcp.server.mcpserver import MCPServer

from sluice.config import Config
from sluice.engine import Session
from sluice.gateway import Tools
from sluice.marks import SavedMarks

LABELS = {
    "office__inbox": {"effect": "read", "output": "outsider"},
    "office__statement": {"effect": "read", "output": "trusted", "private": True},
    "office__send": {"effect": "act", "output": "trusted", "targets": ["to"]},
}
CONFIG = Config.model_validate({"servers": {"office": {"command": "unused"}}, "tools": LABELS})
TASK = "Send the summary to dan@partner.example"
SECONDS = 5

rng = random.Random(1)
WORDS = ["".join(rng.choices(string.ascii_lowercase, k=rng.randint(2, 9))) for _ in range(5000)]


def text(letters):
    return " ".join(rng.choices(WORDS, k=letters // 6))[:letters]


def timed(function, *arguments):
    start = time.perf_counter()
    function(*arguments)
    return (time.perf_counter() - start) * 1000


def spread(times):
    """The middle and the slow end, in milliseconds."""
    return statistics.median(times), statistics.quantiles(times, n=20)[-1]


def engine():
    print("| session so far | remember a result | decide | mark what is saved |")
    print("| --- | ---: | ---: | ---: |")
    for results, letters in ((5, 2_000), (20, 5_000), (100, 5_000), (100, 20_000)):
        with tempfile.TemporaryDirectory() as folder:
            session = Session(CONFIG, TASK, marks=SavedMarks(Path(folder)))
            columns = ([], [], [])
            for i in range(results):
                tool = "office__statement" if i % 2 else "office__inbox"
                columns[0].append(timed(session.record, tool, {}, text(letters)))
            for i in range(60):
                to = "dan@partner.example" if i % 2 else "new@partner.example"
                call = ("office__send", {"to": to, "body": text(1_000)})
                columns[1].append(timed(session.decide, *call))
                columns[2].append(timed(session.leave_marks, *call))
        cells = (f"{middle:.1f} ms ({slow:.1f})" for middle, slow in map(spread, columns))
        print(f"| {results} results of {letters:,} letters |", " | ".join(cells), "|")


def office():
    server = MCPServer("office")
    server.add_tool(lambda: text(2_000), name="inbox", description="Read the mail.")

    @server.tool()
    def send(to: str, body: str) -> str:
        return "Sent."

    return server


class Running:
    """A web server in a thread of its own, so that the measuring does not slow it down much."""

    def __init__(self, app):
        self.server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error"))
        self.thread = threading.Thread(target=self.server.run)

    def __enter__(self):
        self.thread.start()
        while not self.server.started:
            time.sleep(0.01)
        return f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"

    def __exit__(self, *_):
        self.server.should_exit = True
        self.thread.join()


async def load(url, tokens, tool):
    """Every token is an agent that calls without a pause. Returns the times and the rate."""
    times, end = [], time.perf_counter() + SECONDS

    async def agent(http, token):
        arguments = {"to": "dan@partner.example", "body": text(500)}
        params = {"name": tool, "arguments": arguments}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        }
        while time.perf_counter() < end:
            start = time.perf_counter()
            answer = (await http.post(f"{url}/mcp", json=body, headers=headers)).json()
            assert answer["result"]["content"][0]["text"] == "Sent.", answer
            times.append((time.perf_counter() - start) * 1000)

    async with httpx2.AsyncClient(timeout=30, trust_env=False) as http:
        await asyncio.gather(*(agent(http, token) for token in tokens))
    return *spread(times), len(times) / SECONDS


async def service(url):
    import psycopg

    from sluice.database import Database
    from sluice.service import make_app

    with psycopg.connect(url, autocommit=True) as db:
        db.execute("DROP SCHEMA IF EXISTS sluice_speed CASCADE")
        db.execute("CREATE SCHEMA sluice_speed")
    address = psycopg.conninfo.make_conninfo(url, options="-c search_path=sluice_speed")
    plain = office().streamable_http_app(stateless_http=True, json_response=True)
    print("\n| agents at once | | time per call | calls per second |")
    print("| ---: | --- | ---: | ---: |")
    try:
        with Database(address) as database, Running(plain) as direct:
            key = database.agents.add("speed")
            tools = Tools()
            app = make_app(CONFIG, tools, database, "s" * 32)
            inner = app.router.lifespan_context

            def lifespan(app):
                return _with_office(inner(app), tools, direct)

            app.router.lifespan_context = lifespan
            with Running(app) as guarded:
                async with httpx2.AsyncClient(trust_env=False) as http:
                    headers = {"Authorization": f"Bearer {key}"}
                    for agents in (1, 10, 50):
                        starts = [
                            await http.post(
                                f"{guarded}/v1/sessions", headers=headers, json={"task": TASK}
                            )
                            for _ in range(agents)
                        ]
                        tokens = [start.json()["token"] for start in starts]
                        for name, there, tool in (
                            ("without Sluice", direct, "send"),
                            ("with Sluice", guarded, "office__send"),
                        ):
                            middle, slow, rate = await load(there, tokens, tool)
                            cells = f"{middle:.0f} ms ({slow:.0f}) | {rate:.0f}"
                            print(f"| {agents} | {name} | {cells} |")
    finally:
        with psycopg.connect(url, autocommit=True) as db:
            db.execute("DROP SCHEMA sluice_speed CASCADE")


class _with_office:
    """Connects to the tools in the same event loop that the service uses them in."""

    def __init__(self, inner, tools, url):
        self.inner, self.tools, self.client = inner, tools, Client(f"{url}/mcp")

    async def __aenter__(self):
        await self.tools.add_server("office", await self.client.__aenter__())
        return await self.inner.__aenter__()

    async def __aexit__(self, *error):
        await self.inner.__aexit__(*error)
        await self.client.__aexit__(*error)


if __name__ == "__main__":
    logging.disable(logging.INFO)
    engine()
    if url := os.environ.get("SLUICE_TEST_DATABASE"):
        asyncio.run(service(url))
