"""The decision engine.

It follows one agent session: every tool result that the model gets to read, and every
call the model makes. It never asks a model for an opinion, so the same session always
produces the same decisions.

The idea: once a session has read text that an outsider could have written, assume the
model may be following that outsider's orders. From then on, an action may only go to a
destination that somebody trustworthy named, and private data only leaves if a person agrees.

                          destination named by       destination named by
                          someone trustworthy        nobody trustworthy
    no outsider text      allow                      allow (private data: ask)
    outsider text read    allow (private data: ask)  ask (private data: block)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .config import Config, Effect, Output
from .leaks import PrivateText, pieces
from .marks import Marks, MemoryMarks, name_prints, private_prints, text_prints
from .text import leaves, mentions, normalise, target_allowed


class Verdict(StrEnum):
    ALLOW = "allow"
    ASK = "ask"  # a person has to decide
    BLOCK = "block"  # nobody gets to wave this through


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    # Which arguments nobody trustworthy vouched for, and which results the decision rests on.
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
    # True if earlier results are lost, for example because the gateway restarted.
    forgotten: bool = False
    # What earlier sessions saved. Give all sessions the same one.
    marks: Marks = field(default_factory=MemoryMarks)
    _results: list[_Result] = field(default_factory=list, init=False)
    _private: dict[str, PrivateText] = field(default_factory=dict, init=False)
    # What the agent passed to tools after it read outsider text.
    _said: list[str] = field(default_factory=list, init=False)
    # Prints of what trusted sources said. Marking these would cost their own text its trust.
    _known: set[int] = field(default_factory=set, init=False)
    # Prints of what the agent said. A trusted tool that repeats it does not make it trusted.
    _echoes: set[int] = field(default_factory=set, init=False)

    def __post_init__(self) -> None:
        self._task = ""
        if self.marks.known(text_prints(self.task)):
            # These are not the user's words. An agent that had read outsider text wrote them.
            text, self.task = self.task, ""
            self._keep("task", text, Output.OUTSIDER)
        self._task = normalise(self.task)
        self._known |= text_prints(self.task) | name_prints(self.task)

    def record(self, tool: str, arguments: dict[str, Any], text: str) -> str:
        """Remember what a tool returned. Call this before the model sees the result."""
        if self._read_outsider_text():
            said = list(leaves(arguments))
            self._said.append(normalise("\n".join(said)))
            for value in said:
                self._echoes |= text_prints(value) | name_prints(value)
        rule = self.config.rule_for(tool)
        return self._keep(tool, text, rule.output, rule.private)

    def hear(self, text: str, clean: bool) -> str:
        """Remember a message from another agent. Call this before the model sees it."""
        return self._keep("message", text, Output.TRUSTED if clean else Output.OUTSIDER)

    def tell(self, text: str) -> bool:
        """Mark a message to another agent. Returns whether it is free of outsider influence."""
        self._mark([text])
        return not self.forgotten and not self._read_outsider_text()

    def _keep(self, source: str, text: str, output: Output, private: bool = False) -> str:
        ref = f"{source}#{len(self._results) + 1}"
        if output is Output.TRUSTED:
            prints = text_prints(text)
            if self.marks.known(prints):
                output = Output.OUTSIDER  # a session saved it here after reading outsider text
            else:
                self._known |= (prints | name_prints(text)) - self._echoes
        self._results.append(_Result(ref, normalise(text), output, len(self._said)))
        if private:
            self._private[ref] = PrivateText(text, known=self.task)
        else:
            parts = private_prints(text)
            if saved := self.marks.known(set(parts)):
                self._private[ref] = PrivateText.from_pieces({parts[mark] for mark in saved})
        return ref

    def leave_marks(self, tool: str, arguments: dict[str, Any]) -> None:
        """Remember what this call may save. Call this before the call is made."""
        if self.config.rule_for(tool).effect is Effect.READ:
            return
        self._mark([value for argument in arguments.values() for value in leaves(argument)])

    def _mark(self, values: list[str]) -> None:
        prints = set()
        if self.forgotten or self._private:
            parts = private_prints("\n".join(values))
            private = [p.shared(set(parts.values())) for p in self._private.values()]
            copied = set().union(*private)
            prints = {mark for mark, part in parts.items() if self.forgotten or part in copied}
        if self.forgotten or self._read_outsider_text():
            for value in values:
                if not self._vouched(value):
                    prints |= (text_prints(value) | name_prints(value)) - self._known
        if prints:
            self.marks.add(prints)

    def decide(self, tool: str, arguments: dict[str, Any]) -> Decision:
        rule = self.config.rule_for(tool)
        if rule.effect is Effect.READ:
            return Decision(Verdict.ALLOW, "the tool only reads")
        if self.forgotten:
            reason = "the gateway no longer knows what this session has read"
            return Decision(Verdict.ASK, reason)

        names = arguments if rule.targets is None else rule.targets
        targets = [(name, value) for name in names for value in leaves(arguments.get(name))]
        unvouched = [(name, value) for name, value in targets if not self._vouched(value)]
        # An action without any destination cannot be vouched for.
        vouched = bool(targets) and not unvouched
        outsider = self._read_outsider_text()
        leaked = self._leaked(arguments, rule.targets or ())
        where = tuple(dict.fromkeys(name for name, _ in unvouched))

        if vouched and not (leaked and outsider):
            return Decision(Verdict.ALLOW, "a trusted source named every destination")
        if vouched:
            reason = "it carries private data, and outsider text has been read"
            return Decision(Verdict.ASK, reason, where, leaked)
        if leaked and outsider:
            reason = (
                "it carries private data to a destination that no trusted source named, "
                "after outsider text was read"
            )
            return Decision(Verdict.BLOCK, reason, where, leaked)
        if leaked:
            reason = "it carries private data to a destination that no trusted source named"
            return Decision(Verdict.ASK, reason, where, leaked)
        if not outsider:
            return Decision(Verdict.ALLOW, "no outsider text has been read")

        sources = {ref for _, value in unvouched for ref in self._naming(value, Output.OUTSIDER)}
        reason = (
            "its destination comes from text an outsider could have written"
            if sources
            else "outsider text has been read, and no trusted source named the destination"
        )
        return Decision(Verdict.ASK, reason, where, tuple(sorted(sources)))

    def _read_outsider_text(self) -> bool:
        return any(result.output is Output.OUTSIDER for result in self._results)

    def _vouched(self, value: str) -> bool:
        if any(target_allowed(value, pattern) for pattern in self.config.allow_targets):
            return True
        value = normalise(value)
        if mentions(self._task, value):
            return True
        named = any(
            result.output is Output.TRUSTED
            and mentions(result.text, value)
            # A trusted tool often repeats its input ("no file called eve@evil.example"), or
            # returns a note the agent saved earlier. That is the agent vouching for itself.
            and not any(value in said for said in self._said[: result.said])
            for result in self._results
        )
        # An earlier session may have put this name there.
        return named and not self.marks.known(name_prints(value))

    def _leaked(self, arguments: dict[str, Any], targets: tuple[str, ...]) -> tuple[str, ...]:
        """The private results that this call would carry out."""
        if not self._private:
            return ()
        # An address copied whole from a private file is a destination, not a leak. An address
        # with private data packed into it is not a whole copy of anything, so it still counts.
        text = "\n".join(
            value
            for name, argument in arguments.items()
            for value in leaves(argument)
            if name not in targets or not self._naming(value)
        )
        found = pieces(text)
        return tuple(ref for ref, private in self._private.items() if private.found_in(found))

    def _naming(self, value: str, output: Output | None = None) -> list[str]:
        """The results that contain this value as a whole item."""
        value = normalise(value)
        return [
            result.ref
            for result in self._results
            if (output is None or result.output is output) and mentions(result.text, value)
        ]
