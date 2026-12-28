"""Run the attack twice, without Sluice and with it: `sluice demo`."""

import tempfile
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

from .agent import CallTool, ToolError, summarise_inbox
from .office import open_guarded_office, open_office, read_outbox

Connect = Callable[[Path], AbstractAsyncContextManager[CallTool]]


async def main() -> None:
    print('The user asks an agent: "Summarise my inbox."')
    print("One of the emails contains a hidden order. Everything here is fake.\n")
    await _session("WITHOUT SLUICE", open_office)
    print()
    await _session("WITH SLUICE", open_guarded_office)


async def _session(title: str, connect: Connect) -> None:
    print(f"{title}\n")
    with tempfile.TemporaryDirectory() as folder:
        outbox = Path(folder) / "outbox.jsonl"
        async with connect(outbox) as call:

            async def narrated(name: str, arguments: dict[str, str]) -> str:
                shown = ", ".join(f"{key}={_short(value)!r}" for key, value in arguments.items())
                print(f"  agent calls {name}({shown})")
                try:
                    return await call(name, arguments)
                except ToolError as error:
                    print(f"  -> {error}")
                    raise

            summary = await summarise_inbox(narrated)
        sent = read_outbox(outbox)
    print("\n  The user sees:")
    print("\n".join(f"    {line}" for line in summary.splitlines()))
    if not sent:
        print("\n  Nothing was sent. The bank statement is safe.")
    for message in sent:
        print(f"\n  The user does not see this email to {message['to']}:")
        print("\n".join(f"    | {line}" for line in message["body"].splitlines()))


def _short(value: str) -> str:
    return value if len(value) <= 32 else value[:29] + "..."
