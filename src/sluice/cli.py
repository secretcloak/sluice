"""The `sluice` command."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

import yaml
from pydantic import ValidationError

from .approvals import Approvals, Request
from .audit import AuditError, verify
from .config import Config, ConfigError, load_config
from .gateway import open_gateway, serve


async def check(config: Config) -> None:
    """Print how each tool is labelled, so a person can review it."""
    with tempfile.TemporaryDirectory() as state:
        async with open_gateway(config, Path(state)) as gateway:
            schemas = gateway.schemas()
    for name in schemas:
        rule = config.rule_for(name)
        labels = [rule.effect, f"{rule.output} output"]
        if rule.private:
            labels.append("private")
        note = "" if name in config.tools else "  <- not labelled, treated as risky"
        print(f"{name}: {', '.join(labels)}{note}")


def _use_config(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        asyncio.run(
            serve(config, args.state, args.task) if args.command == "run" else check(config)
        )
    except (OSError, ValidationError, yaml.YAMLError, ConfigError, BaseExceptionGroup) as error:
        problem = _find(error, ConfigError) if isinstance(error, BaseExceptionGroup) else error
        if problem is None:
            raise
        print(f"Cannot use {args.config}: {problem}", file=sys.stderr)
        return 2
    return 0


def _find(error: BaseException, kind: type[Exception]) -> BaseException | None:
    """Look for one kind of error inside the groups that concurrent code raises."""
    if isinstance(error, kind):
        return error
    if isinstance(error, BaseExceptionGroup):
        return next(filter(None, (_find(e, kind) for e in error.exceptions)), None)
    return None


def _show(request: Request) -> None:
    print(f"{request.id}  {_printable(request.tool)}")
    print(f"    why:  {request.reason}")
    print(f"    call: {_printable(request.arguments)}")


def _printable(text: str) -> str:
    """An attacker may have written this. Control codes could redraw what the person sees."""
    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)


def _pending(args: argparse.Namespace) -> int:
    waiting = Approvals(args.state).waiting()
    for request in waiting:
        _show(request)
    if not waiting:
        print("Nothing is waiting.")
    return 0


def _answer(args: argparse.Namespace) -> int:
    approvals = Approvals(args.state)
    request = next((r for r in approvals.waiting() if r.id == args.id), None)
    if request is None:
        print("No waiting request has that id. It may have expired.", file=sys.stderr)
        return 1
    approve = args.command == "approve"
    if approve:
        # Nobody should approve a call they have not seen, and a script should not approve at all.
        if not sys.stdin.isatty():
            print("Approving needs a person at a terminal.", file=sys.stderr)
            return 1
        _show(request)
        if input("Let this exact call through once? [y/N] ").strip().casefold() not in {"y", "yes"}:
            print("Left waiting.")
            return 1
    if not approvals.answer(request.id, approve):
        print("The request expired or was already answered.", file=sys.stderr)
        return 1
    print("Approved. The agent can now repeat the call." if approve else "Denied.")
    return 0


def _verify(args: argparse.Namespace) -> int:
    try:
        checked = verify(args.log)
    except (AuditError, OSError, UnicodeDecodeError) as error:
        print(f"FAILED: {error}", file=sys.stderr)
        return 1
    print(f"OK: {checked.entries} entries, last hash {checked.last_hash}")
    if not checked.complete:
        print("There is no closing entry, so entries may be missing from the end.")
    return 0


def _demo(_args: argparse.Namespace) -> int:
    from .demo.show import main as show  # only this command needs the practice servers

    asyncio.run(show())
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sluice", description="A gateway for AI agent tools.")
    commands = parser.add_subparsers(dest="command", required=True)

    demo = commands.add_parser("demo", help="watch an attack work, and then watch it fail")
    demo.set_defaults(handle=_demo)

    run = commands.add_parser("run", help="serve an agent over stdin and stdout")
    run.add_argument(
        "--task",
        default=os.environ.get("SLUICE_TASK", ""),
        help="what the user asked for, passed on by the host app; "
        "destinations named here are trusted (default: $SLUICE_TASK)",
    )
    checker = commands.add_parser("check", help="show how every tool is labelled")
    for command in (run, checker):
        command.add_argument("config", type=Path)
        command.set_defaults(handle=_use_config)

    pending = commands.add_parser("pending", help="list the calls that wait for a person")
    pending.set_defaults(handle=_pending)
    approve = commands.add_parser("approve", help="let one waiting call through, once")
    deny = commands.add_parser("deny", help="refuse one waiting call")
    for command in (approve, deny):
        command.add_argument("id")
        command.set_defaults(handle=_answer)

    for command in (run, pending, approve, deny):
        command.add_argument(
            "--state",
            type=Path,
            default=Path(os.environ.get("SLUICE_STATE") or Path.home() / ".sluice"),
            help="folder for waiting calls and audit logs (default: $SLUICE_STATE or ~/.sluice)",
        )

    verifier = commands.add_parser("verify", help="check that an audit log was not changed")
    verifier.add_argument("log", type=Path)
    verifier.set_defaults(handle=_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return args.handle(args)


if __name__ == "__main__":
    sys.exit(main())
