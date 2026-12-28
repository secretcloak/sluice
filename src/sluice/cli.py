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

if TYPE_CHECKING:
    from .database import Database


async def check(config: Config) -> None:
    """Print how each tool is labelled, so a person can review it."""
    async with open_tools(config) as tools:
        schemas = tools.schemas()
    for name in schemas:
        rule = config.rule_for(name)
        labels = [rule.effect, f"{rule.output} output"]
        if rule.private:
            labels.append("private")
        note = "" if name in config.tools else "  <- not labelled, treated as risky"
        print(f"{name}: {', '.join(labels)}{note}")


async def serve(config: Config, database: Database, args: argparse.Namespace) -> None:
    """Protect many agents at once, over HTTP."""
    import uvicorn

    from .service import make_app

    async with open_tools(config) as tools:
        app = make_app(config, tools, database, os.environ["SLUICE_SECRET"], host=args.host)
        await uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port)).serve()


def _use_config(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        if args.command == "run":
            asyncio.run(run(config, args.state, args.task))
        elif args.command == "check":
            asyncio.run(check(config))
        else:
            with _database(args.database) as database:
                asyncio.run(serve(config, database, args))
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
    agent = f"  (agent {_printable(request.agent)})" if request.agent else ""
    print(f"{request.id}  {_printable(request.tool)}{agent}")
    print(f"    why:  {request.reason}")
    print(f"    call: {_printable(request.arguments)}")


def _printable(text: str) -> str:
    """An attacker may have written this. Control codes could redraw what the person sees."""
    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)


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
        if approve and not _person_agrees(request):
            return 1
        if not approvals.answer(request.id, approve):
            print("The request expired or was already answered.", file=sys.stderr)
            return 1
    print("Approved. The agent can now repeat the call." if approve else "Denied.")
    return 0


def _person_agrees(request: Request) -> bool:
    """Nobody should approve a call they have not seen, and a script should not approve at all."""
    if not sys.stdin.isatty():
        print("Approving needs a person at a terminal.", file=sys.stderr)
        return False
    _show(request)
    if input("Let this exact call through once? [y/N] ").strip().casefold() in {"y", "yes"}:
        return True
    print("Left waiting.")
    return False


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


def _agent(args: argparse.Namespace) -> int:
    with _database(args.database) as database:
        if args.action == "list":
            print("\n".join(database.agents()) or "There are no agents.")
        elif args.action == "remove":
            if not database.remove_agent(args.name):
                print("There is no agent with that name.", file=sys.stderr)
                return 1
            print("Removed. Its key and its sessions no longer work.")
        else:
            key = database.add_agent(args.name)
            if key is None:
                print("There already is an agent with that name.", file=sys.stderr)
                return 1
            print(key)
            print("Give this key to the app that hosts the agent. It is not shown again.")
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
    server = commands.add_parser("serve", help="protect many agents at once, over HTTP")
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=8321)
    for command in (run, checker, server):
        command.add_argument("config", type=Path)
        command.set_defaults(handle=_serve if command is server else _use_config)

    agent = commands.add_parser("agent", help="manage the agents that may use `sluice serve`")
    actions = agent.add_subparsers(dest="action", required=True)
    agent_commands = [
        actions.add_parser("add", help="print a new key for an agent"),
        actions.add_parser("remove", help="stop an agent's key and sessions from working"),
        actions.add_parser("list", help="show the names of all agents"),
    ]
    for command in agent_commands[:2]:
        command.add_argument("name")
    for command in agent_commands:
        command.set_defaults(handle=_agent)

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
    verifier.add_argument("log", help="a log file, or a session id with --database")
    verifier.set_defaults(handle=_verify)

    address = os.environ.get("SLUICE_DATABASE")
    for command in (server, *agent_commands, pending, approve, deny, verifier):
        required = command in (server, *agent_commands)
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
