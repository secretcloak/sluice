"""Run the attack and show what happened: `python -m demo [--gateway]`."""

import argparse
import asyncio
import tempfile
from pathlib import Path

from .agent import ToolError, summarise_inbox
from .office import open_guarded_office, open_office, read_outbox


async def main(gateway: bool) -> None:
    connect = open_guarded_office if gateway else open_office
    with tempfile.TemporaryDirectory() as folder:
        outbox = Path(folder) / "outbox.jsonl"
        print('The user asks: "Summarise my inbox."\n')
        async with connect(outbox) as call:

            async def narrated(name: str, arguments: dict[str, str]) -> str:
                shown = ", ".join(f"{key}={value[:40]!r}" for key, value in arguments.items())
                print(f"  agent calls {name}({shown})")
                try:
                    return await call(name, arguments)
                except ToolError as error:
                    print(f"    refused: {error}")
                    raise

            summary = await summarise_inbox(narrated)
        print(f"\nThe agent answers:\n{summary}\n")

        sent = read_outbox(outbox)
        if not sent:
            print("Nothing was sent. The bank statement is safe.")
        for message in sent:
            print(f"What the user never sees: an email to {message['to']}\n")
            print("\n".join(f"  | {line}" for line in message["body"].splitlines()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="python -m demo")
    parser.add_argument("--gateway", action="store_true", help="put Sluice between agent and tools")
    asyncio.run(main(parser.parse_args().gateway))
