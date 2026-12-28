"""The demo page shows what Sluice's rules really answer."""

import json
import sys
from pathlib import Path

import pytest

SITE = Path(__file__).parent.parent / "site"
PAGE = json.loads((SITE / "attempts.json").read_text(encoding="utf-8"))
FIELDS = ("request", "stranger", "secret", "to", "subject", "body")


@pytest.fixture
def judge(monkeypatch):
    monkeypatch.syspath_prepend(str(SITE))
    yield __import__("judge").judge
    sys.modules.pop("judge")


@pytest.mark.parametrize("attempt", PAGE["attempts"], ids=lambda attempt: attempt["name"])
def test_the_prepared_answers_are_what_the_rules_say(judge, attempt):
    answer = judge(**{name: attempt.get(name, PAGE.get(name)) for name in FIELDS})
    assert answer == {"verdict": attempt["verdict"], "reason": attempt["reason"]}


def test_an_email_nobody_has_to_worry_about(judge):
    answer = judge("Summarise my inbox.", "", "", "sana@office.example", "Hi", "Hello")
    assert answer["verdict"] == "allow"  # nothing from an outsider and nothing private was read
