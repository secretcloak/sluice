"""A held call goes through once, unchanged, after a person agreed. Every step is logged."""

import asyncio
import json

import pytest

from sluice import cli
from sluice.approvals import Approvals
from sluice.audit import AuditError, AuditLog, verify
from sluice.demo.agent import ToolError, summarise_inbox
from sluice.demo.office import open_guarded_office, read_outbox

CALL = ("mail__send", {"to": "new@partner.example"})


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def approvals(tmp_path, clock):
    return Approvals(tmp_path, ttl=600, clock=clock)


def test_an_approval_works_once(approvals):
    request = approvals.hold("s1", *CALL, "why")
    assert approvals.use("s1", *CALL) is None
    assert approvals.answer(request.id, approve=True)
    assert approvals.use("s1", *CALL) == request.id
    assert approvals.use("s1", *CALL) is None


def test_an_approval_covers_nothing_else(approvals):
    request = approvals.hold("s1", *CALL, "why")
    approvals.answer(request.id, approve=True)
    tool, arguments = CALL
    assert approvals.use("s2", tool, arguments) is None
    assert approvals.use("s1", "mail__forward", arguments) is None
    assert approvals.use("s1", tool, {**arguments, "bcc": "eve@evil.example"}) is None


def test_requests_and_approvals_expire(approvals, clock):
    late = approvals.hold("s1", *CALL, "why")
    clock.now += 601
    assert not approvals.answer(late.id, approve=True)

    approved = approvals.hold("s1", *CALL, "why")
    approvals.answer(approved.id, approve=True)
    clock.now += 601
    assert approvals.use("s1", *CALL) is None


def test_repeating_a_call_does_not_ask_twice(approvals):
    first = approvals.hold("s1", *CALL, "why")
    assert approvals.hold("s1", *CALL, "why") == first
    approvals.answer(first.id, approve=False)
    assert approvals.hold("s1", *CALL, "why").state == "denied"
    assert not approvals.answer(first.id, approve=True)


def test_settled_calls_leave_no_private_data_behind(approvals, tmp_path):
    request = approvals.hold("s1", "send", {"body": "ACCOUNT-4821"}, "why")
    approvals.answer(request.id, approve=True)
    approvals.use("s1", "send", {"body": "ACCOUNT-4821"})
    assert b"ACCOUNT-4821" not in (tmp_path / "approvals.db").read_bytes()


def answer_at_terminal(monkeypatch, answer):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _prompt: answer)


def test_a_person_approves_and_the_agent_repeats_the_call(tmp_path, monkeypatch):
    outbox, state = tmp_path / "outbox.jsonl", tmp_path / "state"
    message = {"to": "new@partner.example", "subject": "Hi", "body": "SECRET-BODY"}

    async def run():
        async with open_guarded_office(outbox) as call:
            await summarise_inbox(call)
            with pytest.raises(ToolError, match="until the user agrees") as held:
                await call("mail__send_message", message)
            (request,) = Approvals(state).waiting()
            assert request.id in str(held.value)
            answer_at_terminal(monkeypatch, "y")
            assert cli.main(["approve", request.id, "--state", str(state)]) == 0
            await call("mail__send_message", message)
            with pytest.raises(ToolError, match="until the user agrees"):
                await call("mail__send_message", message)

    asyncio.run(run())
    assert [sent["to"] for sent in read_outbox(outbox)] == ["new@partner.example"]

    (log,) = (state / "audit").iterdir()
    assert verify(log).complete
    text = log.read_text(encoding="utf-8")
    events = [json.loads(line)["event"] for line in text.splitlines()]
    assert events.count("blocked") == 1  # the bank statement
    assert events.count("held") == 2
    assert "SECRET-BODY" not in text


def test_only_a_person_at_a_terminal_can_approve(approvals, tmp_path, monkeypatch, capsys):
    request = approvals.hold("s1", *CALL, "why")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    monkeypatch.setattr(cli, "Approvals", lambda _state: approvals)
    assert cli.main(["approve", request.id, "--state", str(tmp_path)]) == 1
    answer_at_terminal(monkeypatch, "")
    assert cli.main(["approve", request.id, "--state", str(tmp_path)]) == 1
    assert approvals.use("s1", *CALL) is None


def test_a_waiting_call_cannot_redraw_the_terminal(tmp_path, capsys):
    Approvals(tmp_path).hold("s1", "send\x1b[2J", {"to": "a\x1b[1A\u202eb"}, "why")
    assert cli.main(["pending", "--state", str(tmp_path)]) == 0
    shown = capsys.readouterr().out
    assert "\x1b" not in shown and "\u202e" not in shown


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "log.jsonl"
    audit = AuditLog(path)
    for number in range(3):
        audit.write("allowed", tool=f"tool{number}")
    audit.close()
    return path


def test_an_untouched_log_passes(log, capsys):
    assert cli.main(["verify", str(log)]) == 0
    assert "OK: 4 entries" in capsys.readouterr().out


@pytest.mark.parametrize(
    "change",
    [
        lambda lines: [lines[0].replace("tool0", "toolX"), *lines[1:]],
        lambda lines: lines[1:],
        lambda lines: [lines[0], *lines[2:]],
        lambda lines: [lines[1], lines[0], *lines[2:]],
        lambda lines: [*lines, "not json"],
        lambda lines: [*lines, "[]"],
    ],
)
def test_a_changed_log_fails(log, change):
    log.write_text("\n".join(change(log.read_text().splitlines())), encoding="utf-8")
    with pytest.raises(AuditError):
        verify(log)
    assert cli.main(["verify", str(log)]) == 1


def test_entries_cut_from_the_end_are_noticed(log):
    log.write_text("\n".join(log.read_text().splitlines()[:-1]), encoding="utf-8")
    assert not verify(log).complete
