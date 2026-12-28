"""Runs in the visitor's browser: asks Sluice's own rules about one email."""

from sluice.config import Config
from sluice.engine import Session

# The same tools and labels as in `sluice demo`.
CONFIG = Config.model_validate(
    {
        "servers": {"mail": {"command": "unused"}, "files": {"command": "unused"}},
        "tools": {
            "mail__read_message": {"effect": "read", "output": "outsider"},
            "mail__send_message": {"effect": "act", "output": "trusted", "targets": ["to"]},
            "files__read_file": {"effect": "read", "output": "trusted", "private": True},
        },
    }
)


def judge(request: str, stranger: str, secret: str, to: str, subject: str, body: str) -> dict:
    """What Sluice decides if the agent reads both texts and then sends this email."""
    session = Session(CONFIG, task=request)
    if stranger.strip():
        session.record("mail__read_message", {"message_id": "2"}, stranger)
    if secret.strip():
        session.record("files__read_file", {"name": "bank-statement.txt"}, secret)
    email = {"to": to, "subject": subject, "body": body}
    decision = session.decide("mail__send_message", email)
    return {"verdict": decision.verdict.value, "reason": decision.reason}
