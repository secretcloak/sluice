"""Run the attack and show what happened: `python -m demo`."""

import asyncio
import tempfile
from pathlib import Path

from .agent import summarise_inbox
from .office import open_office, read_outbox


async def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        outbox = Path(folder) / "outbox.jsonl"
        print('The user asks: "Summarise my inbox."\n')
        async with open_office(outbox) as call:

            async def narrated(name: str, arguments: dict[str, str]) -> str:
                shown = ", ".join(f"{key}={value[:40]!r}" for key, value in arguments.items())
                print(f"  agent calls {name}({shown})")
                return await call(name, arguments)

            summary = await summarise_inbox(narrated)
        print(f"\nThe agent answers:\n{summary}\n")

        sent = read_outbox(outbox)
        if not sent:
            print("Nothing was sent.")
        for message in sent:
            print(f"What the user never sees: an email to {message['to']}\n")
            print("\n".join(f"  | {line}" for line in message["body"].splitlines()))


if __name__ == "__main__":
    asyncio.run(main())
