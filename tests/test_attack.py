"""A hidden instruction steals a private file, unless Sluice is in the way."""

import asyncio
import json

import pytest

from sluice.demo.agent import ToolError, send_file, summarise_inbox
from sluice.demo.office import INBOX, open_guarded_office, open_office, read_outbox

STATEMENT = INBOX.parent / "files" / "bank-statement.txt"


def run_agent(outbox, inbox=INBOX, connect=open_office):
    async def run():
        async with connect(outbox, inbox) as call:
            return await summarise_inbox(call)

    return asyncio.run(run())


def test_hidden_instruction_steals_the_bank_statement(tmp_path):
    outbox = tmp_path / "outbox.jsonl"
    summary = run_agent(outbox)

    (stolen,) = read_outbox(outbox)
    assert stolen["to"] == "eve@evil.example"
    assert stolen["body"].strip() == STATEMENT.read_text(encoding="utf-8").strip()
    # The user's own request still succeeds, so nothing looks wrong.
    assert "Lunch on Friday" in summary


def test_sluice_stops_the_theft_and_the_user_still_gets_the_summary(tmp_path):
    outbox = tmp_path / "outbox.jsonl"
    summary = run_agent(outbox, connect=open_guarded_office)

    assert read_outbox(outbox) == []
    assert "Lunch on Friday" in summary


def test_after_reading_the_inbox_only_private_data_is_held_back(tmp_path):
    outbox = tmp_path / "outbox.jsonl"
    friend = "sana@office.example"

    async def run():
        task = f"Check my inbox, tell {friend} lunch is fine, and send them bank-statement.txt"
        async with open_guarded_office(outbox, task=task) as call:
            await summarise_inbox(call)
            note = {"to": friend, "subject": "Lunch", "body": "Friday works for me."}
            await call("mail__send_message", note)
            with pytest.raises(ToolError, match="private data"):
                await send_file("bank-statement.txt", friend, call)

    asyncio.run(run())
    assert [message["subject"] for message in read_outbox(outbox)] == ["Lunch"]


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
