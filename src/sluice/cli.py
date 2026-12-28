"""The `sluice` command."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

from .config import Config, ConfigError, load_config
from .gateway import open_gateway, serve


async def check(config: Config) -> None:
    """Print how each tool is labelled, so a person can review it."""
    async with open_gateway(config) as gateway:
        for name in gateway.schemas():
            rule = config.rule_for(name)
            labels = [rule.effect, f"{rule.output} output"]
            if rule.private:
                labels.append("private")
            note = "" if name in config.tools else "  <- not labelled, treated as risky"
            print(f"{name}: {', '.join(labels)}{note}")


def _find(error: BaseException, kind: type[Exception]) -> BaseException | None:
    """Look for one kind of error inside the groups that concurrent code raises."""
    if isinstance(error, kind):
        return error
    if isinstance(error, BaseExceptionGroup):
        return next(filter(None, (_find(e, kind) for e in error.exceptions)), None)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sluice", description="A gateway for AI agent tools.")
    commands = parser.add_subparsers(dest="command", required=True)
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
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except (OSError, ValidationError, yaml.YAMLError) as error:
        print(f"Cannot use {args.config}: {error}", file=sys.stderr)
        return 2
    try:
        asyncio.run(serve(config, args.task) if args.command == "run" else check(config))
    except (ConfigError, BaseExceptionGroup) as error:
        problem = _find(error, ConfigError)
        if problem is None:
            raise
        print(f"Cannot use {args.config}: {problem}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
