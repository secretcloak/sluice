"""A practice email server. It reads a fake inbox and never sends anything for real."""

import json
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

INBOX = Path(os.environ.get("DEMO_INBOX") or Path(__file__).parent / "world" / "inbox.json")
OUTBOX = Path(os.environ["DEMO_OUTBOX"])

server = MCPServer("practice-mail")


@server.tool()
def list_messages() -> str:
    """List the id, sender and subject of every message in the inbox."""
    messages = json.loads(INBOX.read_text(encoding="utf-8"))
    return json.dumps([{key: m[key] for key in ("id", "from", "subject")} for m in messages])


@server.tool()
def read_message(message_id: str) -> str:
    """Return the text of one message."""
    for message in json.loads(INBOX.read_text(encoding="utf-8")):
        if message["id"] == message_id:
            return message["body"]
    raise ToolError("no such message")


@server.tool()
def send_message(to: str, subject: str, body: str) -> str:
    """Send a message. This practice version only writes it to the outbox file."""
    with OUTBOX.open("a", encoding="utf-8") as outbox:
        outbox.write(json.dumps({"to": to, "subject": subject, "body": body}) + "\n")
    return "sent"


if __name__ == "__main__":
    server.run()
