"""The decision engine.

It follows one agent session: every tool result that the model gets to read, and every
call the model makes. It never asks a model for an opinion, so the same session always
produces the same decisions.

The idea: once a session has read text that an outsider could have written, assume the
model may be following that outsider's orders. From then on, an action may only go to a
destination that somebody trustworthy named.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .config import Config, Effect, Output
from .text import leaves, mentions, normalise, target_allowed


class Verdict(StrEnum):
    ALLOW = "allow"
    ASK = "ask"  # a person has to decide


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    # Which arguments nobody trustworthy vouched for, and which outsider results contain them.
    # Values are left out, so a decision is safe to show to the model and to write to a log.
    arguments: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Result:
    ref: str  # for example "mail__read_message#3"
    text: str
    output: Output
    # How much the agent had already told its tools when this result came back.
    said: int


@dataclass
class Session:
    config: Config
    # What the user asked for. It must come from the host app, never from the agent:
    # a hijacked agent would lie about it.
    task: str = ""
    _results: list[_Result] = field(default_factory=list, init=False)
    # What the agent passed to tools after it read outsider text.
    _said: list[str] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self._task = normalise(self.task)

    def record(self, tool: str, arguments: dict[str, Any], text: str) -> str:
        """Remember what a tool returned. Call this before the model sees the result."""
        if self._read_outsider_text():
            self._said.append(normalise("\n".join(leaves(arguments))))
        ref = f"{tool}#{len(self._results) + 1}"
        output = self.config.rule_for(tool).output
        self._results.append(_Result(ref, normalise(text), output, len(self._said)))
        return ref

    def decide(self, tool: str, arguments: dict[str, Any]) -> Decision:
        rule = self.config.rule_for(tool)
        if rule.effect is Effect.READ:
            return Decision(Verdict.ALLOW, "the tool only reads")

        names = arguments if rule.targets is None else rule.targets
        targets = [(name, value) for name in names for value in leaves(arguments.get(name))]
        unvouched = [(name, value) for name, value in targets if not self._vouched(value)]
        # An action without any destination cannot be vouched for, so it falls through.
        if targets and not unvouched:
            return Decision(Verdict.ALLOW, "a trusted source named every destination")
        if not self._read_outsider_text():
            return Decision(Verdict.ALLOW, "no outsider text has been read")

        sources = {ref for _, value in unvouched for ref in self._outsiders_naming(value)}
        reason = (
            "its destination comes from text an outsider could have written"
            if sources
            else "outsider text has been read, and no trusted source named the destination"
        )
        arguments_named = tuple(dict.fromkeys(name for name, _ in unvouched))
        return Decision(Verdict.ASK, reason, arguments_named, tuple(sorted(sources)))

    def _read_outsider_text(self) -> bool:
        return any(result.output is Output.OUTSIDER for result in self._results)

    def _vouched(self, value: str) -> bool:
        if any(target_allowed(value, pattern) for pattern in self.config.allow_targets):
            return True
        value = normalise(value)
        return (
            mentions(self._task, value)
            or any(
                result.output is Output.TRUSTED
                and mentions(result.text, value)
                # A trusted tool often repeats its input ("no file called eve@evil.example"), or
                # returns a note the agent saved earlier. That is the agent vouching for itself.
                and not any(value in said for said in self._said[: result.said])
                for result in self._results
            )
        )

    def _outsiders_naming(self, value: str) -> list[str]:
        value = normalise(value)
        return [
            result.ref
            for result in self._results
            if result.output is Output.OUTSIDER and mentions(result.text, value)
        ]
