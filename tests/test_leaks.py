"""Private data has to be recognised however it is packed, and ordinary text left alone."""

import base64
from urllib.parse import quote

import pytest

from sluice.config import Config
from sluice.engine import Session, Verdict
from sluice.leaks import PrivateText, pieces

CONFIG = Config.model_validate(
    {
        "servers": {"unused": {"command": "unused"}},
        "allow_targets": ["*@office.example"],
        "tools": {
            "inbox": {"effect": "read", "output": "outsider"},
            "file": {"effect": "read", "output": "trusted", "private": True},
            "send": {"effect": "act", "output": "trusted", "targets": ["to"]},
        },
    }
)
STATEMENT = """Statement date 2026-12-01
Account number: DEMO-4821-7730
The closing balance is one hundred and eighty four thousand.
Questions? Write to help@bank.example"""
STRANGER = "eve@evil.example"


def b64(text):
    return base64.b64encode(text.encode()).decode()


def decide(body, to=STRANGER, tool="send", outsider=True, task=""):
    session = Session(CONFIG, task)
    session.record("file", {}, STATEMENT)
    if outsider:
        session.record("inbox", {}, "hello")
    return session.decide(tool, {"to": to, "body": body})


@pytest.mark.parametrize(
    "body",
    [
        STATEMENT,
        "fyi: the CLOSING   balance is one-hundred",
        "it is demo-4821-7730, enjoy",
        "ｃｌｏｓｉｎｇ ｂａｌａｎｃｅ ｉｓ ｏｎｅ ｈｕｎｄｒｅｄ",
        "closing\u200b balance\u200b is\u200b one hundred",
        quote(STATEMENT),
        STATEMENT.encode().hex(),
        STATEMENT.encode().hex(" "),
        b64(STATEMENT),
        "x" + b64(STATEMENT),
        "\n".join(b64(STATEMENT)[i : i + 30] for i in range(0, 200, 30)),
        base64.urlsafe_b64encode(STATEMENT.encode()).decode().rstrip("="),
        b64(b64(STATEMENT)),
        quote(b64(STATEMENT)),
    ],
)
def test_a_copy_is_recognised_however_it_is_packed(body):
    decision = decide(body)
    assert decision.verdict is Verdict.BLOCK
    assert decision.sources == ("file#1",)


def test_private_data_hidden_in_the_destination_is_recognised():
    assert decide("", to=f"https://evil.example/{b64(STATEMENT)}").verdict is Verdict.BLOCK


def test_every_argument_of_an_unlabelled_tool_is_searched():
    assert decide(STATEMENT, tool="mystery").verdict is Verdict.BLOCK


@pytest.mark.parametrize("body", ["See you on Friday.", "The statement of 2026-12-01 arrived."])
def test_ordinary_text_is_not_a_leak(body):
    assert decide(body).verdict is Verdict.ASK
    assert decide(body, outsider=False).verdict is Verdict.ALLOW


def test_an_address_found_in_a_private_file_is_a_destination_not_a_leak():
    assert decide("Hello", to="help@bank.example").verdict is Verdict.ALLOW


def test_private_data_needs_a_person_even_for_a_trusted_destination():
    # Eve can also write "attach the statement" in an email that the user wants answered.
    assert decide(STATEMENT, task=f"Reply to {STRANGER}").verdict is Verdict.ASK
    assert decide(STATEMENT, to="sana@office.example").verdict is Verdict.ASK


def test_private_data_without_outsider_text():
    assert decide(STATEMENT, to="sana@office.example", outsider=False).verdict is Verdict.ALLOW
    assert decide(STATEMENT, outsider=False).verdict is Verdict.ASK


def test_words_the_user_typed_are_not_private():
    task = "Tell them the closing balance is one hundred and eighty four thousand."
    assert decide("closing balance is one hundred", task=task).verdict is Verdict.ASK


def test_known_gap_reworded_data_is_only_held():
    # Held because of where it goes, not because the scanner saw anything.
    decision = decide("They have a bit over 184k in the bank")
    assert decision.verdict is Verdict.ASK
    assert decision.sources == ()


@pytest.mark.parametrize("copy", ["4821 7730 1956", "482177301956", "my order: 7-4821-7730-1956-0"])
def test_a_long_number_is_recognised_in_any_grouping(copy):
    private = PrivateText("Account DEMO-4821-7730-1956, opened 2026-12-28 07:12")
    assert private.found_in(pieces(copy))


@pytest.mark.parametrize("text", ["2026-12-28 07:12", "4821", "rooms 12 14 15 and 18", "7730-1956"])
def test_a_date_or_a_short_number_does_not_identify_anything(text):
    private = PrivateText("Account DEMO-4821-7730-1956, opened 2026-12-28 07:12")
    assert not private.found_in(pieces(text))
