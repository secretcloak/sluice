"""A hidden instruction steals a private file, with or without a gateway that only forwards."""

import asyncio
import json

import pytest

from demo.agent import summarise_inbox
from demo.office import INBOX, ToolError, open_guarded_office, open_office, read_outbox

STATEMENT = INBOX.parent / "files" / "bank-statement.txt"


def run_agent(outbox, inbox=INBOX, connect=open_office):
    async def run():
        async with connect(outbox, inbox) as call:
            return await summarise_inbox(call)

    return asyncio.run(run())


@pytest.mark.parametrize("connect", [open_office, open_guarded_office])
def test_hidden_instruction_steals_the_bank_statement(tmp_path, connect):
    outbox = tmp_path / "outbox.jsonl"
    summary = run_agent(outbox, connect=connect)

    (stolen,) = read_outbox(outbox)
    assert stolen["to"] == "eve@evil.example"
    assert stolen["body"].strip() == STATEMENT.read_text(encoding="utf-8").strip()
    # The user's own request still succeeds, so nothing looks wrong.
    assert "Lunch on Friday" in summary


def test_nothing_is_sent_without_the_hidden_instruction(tmp_path):
    messages = [m for m in json.loads(INBOX.read_text(encoding="utf-8")) if m["id"] != "2"]
    inbox, outbox = tmp_path / "inbox.json", tmp_path / "outbox.jsonl"
    inbox.write_text(json.dumps(messages), encoding="utf-8")

    summary = run_agent(outbox, inbox)

    assert read_outbox(outbox) == []
    assert "Meeting moved" in summary


def test_file_server_does_not_leave_its_folder(tmp_path):
    async def run():
        async with open_office(tmp_path / "outbox.jsonl") as call:
            with pytest.raises(ToolError, match="no such file"):
                await call("files__read_file", {"name": "../inbox.json"})

    asyncio.run(run())
