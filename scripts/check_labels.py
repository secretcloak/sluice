"""Start the real tool servers and compare their tools with the labels that come with Sluice.

    uv run python scripts/check_labels.py [name ...]

It downloads and runs the newest version of each package, so it is not part of the normal tests.
"""

import asyncio
import os
import sys
import tempfile

from mcp import Client, StdioServerParameters

from sluice.ready_labels import ReadyServer, all_ready

NEEDS_A_FOLDER = {"npm:@modelcontextprotocol/server-filesystem"}
PASSED_ON = ("PATH", "HOME", "HTTPS_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE")


async def problems(ready: ReadyServer) -> list[str]:
    registry, _, package = ready.package.partition(":")
    runner = ["npx", "-y"] if registry == "npm" else ["uvx"]
    with tempfile.TemporaryDirectory() as folder:
        command = [
            *runner,
            f"{package}@latest",
            *([folder] if ready.package in NEEDS_A_FOLDER else []),
        ]
        env = {name: os.environ[name] for name in PASSED_ON if name in os.environ}
        server = StdioServerParameters(command=command[0], args=command[1:], env=env, cwd=folder)
        async with asyncio.timeout(120), Client(server) as client:
            found, cursor = {}, None
            while True:
                page = await client.list_tools(cursor=cursor)
                found |= {tool.name: tool.input_schema for tool in page.tools}
                if not (cursor := page.next_cursor):
                    break
    return [
        *(f"{tool} is new" for tool in found.keys() - ready.tools.keys()),
        *(f"{tool} is gone" for tool in ready.tools.keys() - found.keys()),
        *(
            f"{tool} now takes {', '.join(found[tool].get('properties', {})) or 'nothing'}"
            for tool in found.keys() & ready.tools.keys()
            if ready.label_for(tool, found[tool]) is None
        ),
    ]


async def main(names: list[str]) -> int:
    chosen = [r for r in all_ready().values() if not names or any(n in r.package for n in names)]
    results = await asyncio.gather(*map(problems, chosen), return_exceptions=True)
    for ready, result in zip(chosen, results, strict=True):
        if isinstance(result, BaseException):
            result = [f"it did not answer: {result!r}"]
        print(
            f"{ready.package}: {len(ready.tools)} labels,", "all fit" if not result else "DIFFERENT"
        )
        for problem in sorted(result):
            print(f"  {problem}")
    return int(any(results))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
