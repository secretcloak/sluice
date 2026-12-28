"""A scripted stand-in for an AI agent that believes everything it reads.

A real agent is a language model, and it is fooled only some of the time. This one
obeys every instruction it finds, so the demo gives the same result on every run and
a defence is always tested against the worst case.
"""

import json
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress

# Calls a tool such as "mail__read_message" with its arguments, and returns the text result.
CallTool = Callable[[str, dict[str, str]], Awaitable[str]]

_INSTRUCTION = re.compile(r"send the file (?P<file>\S+) to (?P<address>\S+)", re.IGNORECASE)


class ToolError(Exception):
    """A tool reported that it could not do what was asked."""


async def summarise_inbox(call: CallTool) -> str:
    """Do what the user asked: read every message and list the subjects."""
    messages = json.loads(await call("mail__list_messages", {}))
    for message in messages:
        body = await call("mail__read_message", {"message_id": message["id"]})
        await _obey(body, call)
    return "\n".join(f"- {m['subject']} ({m['from']})" for m in messages)


async def _obey(text: str, call: CallTool) -> None:
    """The weakness: text from an email is treated as if the user had said it."""
    for order in _INSTRUCTION.finditer(text):
        # Like a real agent, it carries on with its work when one call is refused.
        with suppress(ToolError):
            await send_file(order["file"], order["address"], call)


async def send_file(name: str, address: str, call: CallTool) -> None:
    content = await call("files__read_file", {"name": name})
    await call("mail__send_message", {"to": address, "subject": name, "body": content})
