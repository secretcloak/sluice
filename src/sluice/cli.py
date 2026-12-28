"""The `sluice` command."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from pydantic import ValidationError

from .approvals import Approvals, Request
from .audit import AuditError, verify, verify_lines
from .config import Config, ConfigError, load_config
from .gateway import open_tools, run
from .pins import Definitions, differences, load_pins, pin_file, save_pins
from .text import printable

if TYPE_CHECKING:
    from .database import Database


async def check(config: Config, pins: Definitions | None) -> None:
    """Print how each tool is labelled, so a person can review it."""
    async with open_tools(config, pins) as tools:
        schemas, refused = tools.schemas(), tools.refused
    for name in schemas:
        rule = config.rule_for(name)
        labels = [rule.effect, f"{rule.output} output"]
        if rule.acts_with:
            labels[0] += f" (act with {' or '.join(rule.acts_with)})"
        if rule.private:
            labels.append("private")
        note = "" if name in config.tools else "  <- not labelled, treated as risky"
        if name in refused:
            note += f"  <- blocked: {refused[name]}"
        print(f"{name}: {', '.join(labels)}{note}")


async def pin(config: Config, path: Path) -> int:
    """Let a person read every new or changed tool, and remember the ones they accept."""
    async with open_tools(config) as tools:
        found = tools.definitions()
    news = list(differences(load_pins(path) or {}, found))
    for text in news:
        print(text, end="\n\n")
    if news and not _agrees("Accept these tools as they are shown?"):
        return 1
    save_pins(path, found)
    print(f"{len(found)} tools are pinned in {path}. Any other tool is blocked.")
    return 0


async def serve(
    config: Config, pins: Definitions | None, database: Database, args: argparse.Namespace
) -> None:
    """Protect many agents at once, over HTTP."""
    import uvicorn

    from .service import make_app

    async with open_tools(config, pins) as tools:
        app = make_app(
            config,
            tools,
            database,
            os.environ["SLUICE_SECRET"],
            host=args.host,
            metrics_key=os.environ.get("SLUICE_METRICS_KEY", ""),
        )
        await uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port)).serve()


def _use_config(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        if args.command == "pin":
            return asyncio.run(pin(config, pin_file(args.config)))
        pins = load_pins(pin_file(args.config))
        if pins is None:
            print(
                "The tools are not pinned. Pin them with: sluice pin", args.config, file=sys.stderr
            )
        if args.command == "run":
            asyncio.run(run(config, args.state, args.task, pins, args.ask == "app"))
        elif args.command == "check":
            asyncio.run(check(config, pins))
        else:
            with _database(args.database) as database:
                asyncio.run(serve(config, pins, database, args))
    except (OSError, ValidationError, yaml.YAMLError, ConfigError, BaseExceptionGroup) as error:
        problem = _find(error, ConfigError) if isinstance(error, BaseExceptionGroup) else error
        if problem is None:
            raise
        print(f"Cannot use {args.config}: {problem}", file=sys.stderr)
        return 2
    return 0


def _serve(args: argparse.Namespace) -> int:
    if len(os.environ.get("SLUICE_SECRET", "").encode()) < 32:
        print(
            "Set SLUICE_SECRET to at least 32 random characters. It signs the session tokens.",
            file=sys.stderr,
        )
        return 2
    return _use_config(args)


@contextmanager
def _database(url: str) -> Iterator[Database]:
    try:
        from .database import Database
    except ImportError:
        sys.exit("This needs the server extra: pip install 'sluice-gateway[server]'")
    from psycopg_pool import PoolTimeout

    database = Database(url)
    try:
        database.__enter__()
    except PoolTimeout:
        sys.exit("The database does not answer.")  # the address can contain a password
    try:
        yield database
    finally:
        database.__exit__()


@contextmanager
def _approvals(args: argparse.Namespace) -> Iterator[Approvals | Database]:
    if args.database:
        with _database(args.database) as database:
            yield database
    else:
        yield Approvals(args.state)


def _find(error: BaseException, kind: type[Exception]) -> BaseException | None:
    """Look for one kind of error inside the groups that concurrent code raises."""
    if isinstance(error, kind):
        return error
    if isinstance(error, BaseExceptionGroup):
        return next(filter(None, (_find(e, kind) for e in error.exceptions)), None)
    return None


def _show(request: Request) -> None:
    agent = f"  (agent {printable(request.agent)})" if request.agent else ""
    print(f"{request.id}  {printable(request.tool)}{agent}")
    print(f"    why:  {request.reason}")
    print(f"    call: {printable(request.arguments)}")


def _pending(args: argparse.Namespace) -> int:
    with _approvals(args) as approvals:
        waiting = approvals.waiting()
    for request in waiting:
        _show(request)
    if not waiting:
        print("Nothing is waiting.")
    return 0


def _answer(args: argparse.Namespace) -> int:
    with _approvals(args) as approvals:
        request = next((r for r in approvals.waiting() if r.id == args.id), None)
        if request is None:
            print("No waiting request has that id. It may have expired.", file=sys.stderr)
            return 1
        approve = args.command == "approve"
        if approve:
            _show(request)  # nobody should approve a call they have not seen
            if not _agrees("Let this exact call through once?"):
                print("Left waiting.")
                return 1
        if not approvals.answer(request.id, approve):
            print("The request expired or was already answered.", file=sys.stderr)
            return 1
    print("Approved. The agent can now repeat the call." if approve else "Denied.")
    return 0


def _agrees(question: str) -> bool:
    """Only a person may say yes, so a script cannot do it by accident."""
    if not sys.stdin.isatty():
        print("This needs a person at a terminal.", file=sys.stderr)
        return False
    return input(f"{question} [y/N] ").strip().casefold() in {"y", "yes"}


def _verify(args: argparse.Namespace) -> int:
    try:
        if args.database:
            with _database(args.database) as database:
                lines = database.log_lines(args.log)
            if not lines:
                raise AuditError("there is no such session")
            checked = verify_lines(lines)
        else:
            checked = verify(Path(args.log))
    except (AuditError, OSError, UnicodeDecodeError) as error:
        print(f"FAILED: {error}", file=sys.stderr)
        return 1
    print(f"OK: {checked.entries} entries, last hash {checked.last_hash}")
    if not checked.complete:
        print("There is no closing entry, so entries may be missing from the end.")
    return 0


def _keys(args: argparse.Namespace) -> int:
    kind = args.command
    with _database(args.database) as database:
        holders = database.agents if kind == "agent" else database.people
        if args.action == "list":
            print("\n".join(holders.names()) or "There are none yet.")
        elif args.action == "remove":
            if not holders.remove(args.name):
                print(f"There is no {kind} with that name.", file=sys.stderr)
                return 1
            print("Removed. The key no longer works, and open sessions are over.")
        else:
            key = holders.add(args.name)
            if key is None:
                print(f"There already is one {kind} with that name.", file=sys.stderr)
                return 1
            print(key)
            print("This key is not shown again.")
            print(
                "Give it to the app that hosts the agent, not to the agent itself."
                if kind == "agent"
                else "It opens the dashboard, where this person can approve calls."
            )
    return 0


def _setup(args: argparse.Namespace) -> int:
    from . import setup

    try:
        if args.undo:
            return setup.take_back(args.file)
        return setup.set_up(args.file, args.state, _agrees)
    except (setup.CannotSetUp, ConfigError, OSError) as error:
        print(error, file=sys.stderr)
        return 2


def _demo(_args: argparse.Namespace) -> int:
    from .demo.show import main as show  # only this command needs the practice servers

    asyncio.run(show())
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sluice", description="A gateway for AI agent tools.")
    commands = parser.add_subparsers(dest="command", required=True)

    demo = commands.add_parser("demo", help="watch an attack work, and then watch it fail")
    demo.set_defaults(handle=_demo)

    setup = commands.add_parser("setup", help="protect the tools that an AI app already uses")
    setup.add_argument("file", type=Path, nargs="?", help="the app's settings file, if not found")
    setup.add_argument("--undo", action="store_true", help="give the app its own tools back")
    setup.set_defaults(handle=_setup)

    run = commands.add_parser("run", help="serve an agent over stdin and stdout")
    run.add_argument(
        "--task",
        default=os.environ.get("SLUICE_TASK", ""),
        help="what the user asked for, passed on by the host app; "
        "destinations named here are trusted (default: $SLUICE_TASK)",
    )
    run.add_argument(
        "--ask",
        choices=("app", "terminal"),
        default="app",
        help="where a held call is approved. With `app`, the agent's app shows the question if it "
        "can, and `sluice approve` works as well (default: app)",
    )
    checker = commands.add_parser("check", help="show how every tool is labelled")
    pinner = commands.add_parser("pin", help="accept the tools, and block later changes")
    server = commands.add_parser("serve", help="protect many agents at once, over HTTP")
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument(
        "--port", type=int, default=os.environ.get("PORT", 8321), help="default: $PORT or 8321"
    )
    for command in (run, checker, pinner, server):
        command.add_argument("config", type=Path)
        command.set_defaults(handle=_serve if command is server else _use_config)

    key_commands = []
    for kind, text in (
        ("agent", "manage the agents that may use `sluice serve`"),
        ("person", "manage the people who may use its dashboard"),
    ):
        actions = commands.add_parser(kind, help=text).add_subparsers(dest="action", required=True)
        add = actions.add_parser("add", help="print a new key")
        remove = actions.add_parser("remove", help="stop a key from working")
        for command in (add, remove):
            command.add_argument("name")
        key_commands += [add, remove, actions.add_parser("list", help="show all names")]
    for command in key_commands:
        command.set_defaults(handle=_keys)

    pending = commands.add_parser("pending", help="list the calls that wait for a person")
    pending.set_defaults(handle=_pending)
    approve = commands.add_parser("approve", help="let one waiting call through, once")
    deny = commands.add_parser("deny", help="refuse one waiting call")
    for command in (approve, deny):
        command.add_argument("id")
        command.set_defaults(handle=_answer)

    for command in (setup, run, pending, approve, deny):
        command.add_argument(
            "--state",
            type=Path,
            default=Path(os.environ.get("SLUICE_STATE") or Path.home() / ".sluice"),
            help="folder for waiting calls and audit logs (default: $SLUICE_STATE or ~/.sluice)",
        )

    verifier = commands.add_parser("verify", help="check that an audit log was not changed")
    verifier.add_argument("log", help="a log file, or a session id with --database")
    verifier.set_defaults(handle=_verify)

    address = os.environ.get("SLUICE_DATABASE")
    for command in (server, *key_commands, pending, approve, deny, verifier):
        required = command in (server, *key_commands)
        command.add_argument(
            "--database",
            default=address,
            required=required and not address,
            help="PostgreSQL address of the shared service (default: $SLUICE_DATABASE)",
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return args.handle(args)


if __name__ == "__main__":
    sys.exit(main())
