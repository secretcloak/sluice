"""Asks the user about a held call inside the AI app they are already using.

MCP calls this elicitation. The app shows the question to the user, and the model has no part in
the answer. An app that cannot do this leaves the call waiting for `sluice approve`.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import mcp_types as types
from mcp.shared.exceptions import MCPError

from .approvals import Approvals, Request
from .text import printable

ALLOW, REFUSE = "Allow once", "Refuse"
LONGEST = 2000  # nobody reads more than this in a small window
PATIENCE = 540  # seconds. The request itself expires after ten minutes
_FORM = types.ClientCapabilities(
    elicitation=types.ElicitationCapability(form=types.FormElicitationCapability())
)


class AnswerNeeded(Exception):
    """The app has to ask the user and then send the same call again, with the answer."""

    def __init__(self, result: types.InputRequiredResult) -> None:
        super().__init__("the user has to answer first")
        self.result = result


class AppUser:
    """The person in front of the app that made this call."""

    def __init__(self, ctx: Any, approvals: Approvals) -> None:
        self._ctx, self._approvals = ctx, approvals

    async def answers(self, request: Request) -> bool:
        """Put the question to the user. True if they said yes or no, and it is stored."""
        question = _question(request)
        if question is None or not self._ctx.session.check_client_capability(_FORM):
            return False
        if self._ctx.protocol_version >= "2026-07-28":
            params = types.CallToolRequestParams.model_validate(self._ctx.params)
            # The id belongs to this exact call, so an answer to another call cannot count here.
            answer = (params.input_responses or {}).get(request.id)
            if answer is None:
                raise AnswerNeeded(types.InputRequiredResult(input_requests={request.id: question}))
        else:
            try:
                async with asyncio.timeout(PATIENCE):
                    answer = await self._ctx.session.elicit_form(
                        question.params.message,
                        question.params.requested_schema,
                        related_request_id=self._ctx.request_id,
                    )
            except (TimeoutError, MCPError):
                return False
        choice = _choice(answer)
        if choice is None:
            return False
        return await asyncio.to_thread(self._approvals.answer, request.id, choice)


def _choice(answer: Any) -> bool | None:
    """Only the clear choice to allow is a yes. Closing the window decides nothing."""
    if not isinstance(answer, types.ElicitResult) or answer.action == "cancel":
        return None
    return answer.action == "accept" and (answer.content or {}).get("answer") == ALLOW


def _question(request: Request) -> types.ElicitRequest | None:
    # An attacker may have written the arguments. In a block of code, one argument on each line, a
    # link cannot hide its address and a line break cannot pretend to be a new line of ours.
    arguments = "\n".join(
        f"{json.dumps(name)}: {json.dumps(value)}"
        for name, value in json.loads(request.arguments).items()
    )
    message = printable(
        f"Sluice stopped the agent before it could use {request.tool}, because {request.reason}. "
        "Did you want this?",
    )
    message += f"\n\n```\n{arguments}\n```"
    if len(message) > LONGEST:
        return None
    return types.ElicitRequest(
        params=types.ElicitRequestFormParams(
            message=message,
            requested_schema={
                "type": "object",
                "properties": {
                    # No default, so that pressing Enter without looking is not a yes.
                    "answer": {"type": "string", "title": "This call", "enum": [REFUSE, ALLOW]}
                },
                "required": ["answer"],
            },
        )
    )
