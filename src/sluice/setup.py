"""Puts Sluice in front of the tool servers that an AI app already uses.

It reads the app's own list of servers, drafts a label for every tool, and replaces the list with
Sluice. The drafts are cautious: what a tool says about itself can only make its label looser
where the rest of its description agrees.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .config import Config, ConfigError, load_config
from .gateway import SEPARATOR, open_tools
from .pins import Definitions, pin_file, save_pins
from .ready_labels import ready_for

OWN_NAME = "sluice"
START_SECONDS = 90  # the first start of a server may have to download it

_SECRET_NAME = re.compile(
    r"key|token|secret|passw|pwd|credential|auth|cookie|header|dsn|(^|_)pat($|_)", re.IGNORECASE
)
_SECRET_VALUE = re.compile(
    r"^(gh[a-z]_|github_pat_|glpat-|sk-|xox[a-z]-|ntn_|secret_|AKIA|eyJ)|://[^/\s:@]*:[^/\s@]+@"
)
_VARIABLE = re.compile(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}")
# Arguments through which a tool that "only reads" can still send something out or write a file.
_WAYS_OUT = set(
    [
        "url",
        "urls",
        "uri",
        "href",
        "link",
        "domain",
        "host",
        "webhook",
        "filename",
        "output",
        "save",
        "destination",
    ]
)
# Arguments that usually decide where an action lands. Only ever offered as a suggestion.
_LANDS = re.compile(
    r"^(to|cc|bcc|path|url|uri|email|recipients?|destination|channel(_?id)?|repo|owner|branch"
    r"|(file|repo|output)_?path|[a-z_]*(page|block|user|chat|database|data_source)_id|parent)$",
    re.IGNORECASE,
)


class CannotSetUp(Exception):
    """Something a person has to decide or repair first. Nothing was changed."""


@dataclass
class App:
    """An AI app, and the file in which it lists its tool servers."""

    name: str
    file: Path


@dataclass
class Plan:
    """Everything that setting up would write, for a person to agree to."""

    app: App
    config_file: Path
    text: str
    pins: Definitions
    protected: list[str]
    left_out: dict[str, str] = field(default_factory=dict)  # server -> why it stays unprotected
    new_keys: list[Path] = field(default_factory=list)
    ready: set[str] = field(default_factory=set)  # tools whose label comes with Sluice


def known_apps(home: Path, folder: Path, env: dict[str, str]) -> list[App]:
    """The places where well-known apps keep their list, on every system."""
    roaming = Path(env.get("APPDATA") or home / "AppData/Roaming")
    local = Path(env.get("LOCALAPPDATA") or home / "AppData/Local")
    claude = "Claude/claude_desktop_config.json"
    store = [package / "LocalCache/Roaming" / claude for package in local.glob("Packages/Claude_*")]
    desktop = [
        *store,  # the app from the Windows store ignores the usual place
        roaming / claude,
        home / "Library/Application Support" / claude,
        home / ".config" / claude,
    ]
    return [
        *(App("Claude Desktop", file) for file in desktop),
        App("Cursor", home / ".cursor/mcp.json"),
        App("Cursor", folder / ".cursor/mcp.json"),
        App("VS Code", folder / ".vscode/mcp.json"),
        App("Claude Code", folder / ".mcp.json"),
    ]


def find_app(file: Path | None, apps: list[App]) -> App:
    if file:
        file = file.expanduser().absolute()
        name = next((app.name for app in apps if app.file == file), file.parent.name)
        return App(name, file)
    found = [app for app in apps if app.file.is_file() and _servers_in(app.file)[1]]
    if not found:
        raise CannotSetUp(
            "No app with tool servers was found. Name its settings file: sluice setup <file>"
        )
    if len(found) > 1:
        choices = "\n".join(f'  sluice setup "{app.file}"' for app in found)
        raise CannotSetUp(f"More than one app has tool servers. Choose one:\n{choices}")
    return found[0]


def _servers_in(file: Path) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """The key that holds the servers, the servers, and the whole file."""
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise CannotSetUp(f"{file} cannot be read as JSON: {error}") from error
    if isinstance(data, dict):
        for key in ("mcpServers", "servers"):  # VS Code uses the second
            servers = data.get(key)
            if isinstance(servers, dict) and all(isinstance(s, dict) for s in servers.values()):
                return key, servers, data
    return "mcpServers", {}, data if isinstance(data, dict) else {}


class Secrets:
    """Moves keys out of the settings into files that only this user can read."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self.written: list[Path] = []

    def hide(self, server: str, name: str, value: str) -> str:
        """Returns what to write in the configuration instead of the value."""
        value = _VARIABLE.sub(r"${env:\1}", value)
        if "${" in re.sub(r"\$\{env:[^{}]+\}", "", value):
            raise ValueError(f"it uses a placeholder that Sluice does not know: {name}")
        secret = _SECRET_NAME.search(name) or _SECRET_VALUE.search(value)
        if "${" in value or not secret or len(value) < 8:
            return value
        # Only the key itself is kept, so that it is also recognised without the word before it.
        scheme, space, key = value.partition(" ")
        if not space or scheme.casefold() not in ("bearer", "basic", "token"):
            scheme, space, key = "", "", value
        file = self._folder / _slug(f"{server}-{name}")
        if not file.exists() or file.read_text(encoding="utf-8") != key:
            while file.exists():
                file = file.with_name(file.name + "-new")
            self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(
                os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8"
            ) as out:
                out.write(key)
            self.written.append(file)
        return f"{scheme}{space}${{file:{file}}}"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-") or "app"


def translate(name: str, entry: dict[str, Any], secrets: Secrets) -> dict[str, Any]:
    """The same server in Sluice's own words. Raises ValueError if that is not possible."""
    if entry.get("type") == "sse":
        raise ValueError("it uses the old SSE transport")
    if "envFile" in entry:
        raise ValueError("it reads its settings from an envFile")
    if "url" in entry:
        headers = entry.get("headers") or {}
        hidden = {key: secrets.hide(name, key, str(value)) for key, value in headers.items()}
        url = secrets.hide(name, "", str(entry["url"]))
        if "${" in url:
            raise ValueError("its address contains a key")
        return {"url": url} | ({"headers": hidden} if hidden else {})
    if "command" not in entry:
        raise ValueError("it has neither a command nor a url")
    args, before = [], ""
    for arg in map(str, entry.get("args") or []):
        flag, equals, value = arg.partition("=")
        if arg.startswith("-") and equals:
            args.append(f"{flag}={secrets.hide(name, flag, value)}")
        else:
            args.append(secrets.hide(name, before, arg))
        before = arg if arg.startswith("--") else ""
    server: dict[str, Any] = {"command": str(entry["command"]), "args": args}
    if env := entry.get("env"):
        server["env"] = {key: secrets.hide(name, key, str(value)) for key, value in env.items()}
    if cwd := entry.get("cwd"):
        server["cwd"] = str(cwd)
    return server


def _can_send(argument: str) -> bool:
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", argument).casefold()
    return bool(_WAYS_OUT & set(re.split(r"[^a-z0-9]+", words))) or "file name" in words


def draft(definition: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """A cautious label for one tool, and a remark for the person who reviews it."""
    says = definition.get("annotations") or {}
    schema = definition.get("inputSchema", {})
    arguments = list(schema.get("properties", {}))
    ways_out = [name for name in arguments if _can_send(name)]
    label: dict[str, Any] = {"effect": "act", "output": "outsider"}
    if says.get("openWorldHint") is not True:
        label["private"] = True
    if says.get("readOnlyHint") is not True:
        lands = [name for name in arguments if _LANDS.search(name)]
        if lands and len(lands) < len(arguments):
            return label, f"targets: [{', '.join(lands)}]"
        return label, ""
    if set(ways_out) & set(schema.get("required", [])):
        return label, f"says it only reads, but {ways_out[0]} could send or save something"
    remark = "" if "private" in label else "what the agent asks here goes to an outside service"
    label["effect"] = "read"
    if ways_out:
        label["acts_with"] = ways_out
    return label, remark


Label = tuple[dict[str, Any], str]


def ready_ones(server: dict[str, Any], name: str, tools: Definitions) -> dict[str, Label]:
    """The labels that come with Sluice for the tools of one server."""
    if not (ready := ready_for(server)):
        return {}
    labels = {
        tool: ready.label_for(tool.removeprefix(name + SEPARATOR), definition["inputSchema"])
        for tool, definition in tools.items()
    }
    return {tool: label for tool, label in labels.items() if label}


def write_config(
    servers: dict[str, dict[str, Any]], tools: Definitions, ready: dict[str, Label]
) -> str:
    lines = [
        "# Written by `sluice setup`. Labels marked DRAFT are guesses from what a tool says about",
        "# itself, so please review them. The others come with Sluice for that package.",
        "#",
        "# effect:  read = changes nothing and sends nothing out. act = everything else",
        "# output:  outsider = other people may have written it. trusted = only you",
        "# private: true = what the tool returns must not leak",
        "# acts_with: a tool that reads becomes one that acts when it gets one of these arguments",
        "# targets: the arguments that decide where an action lands. Without it, all count.",
        "#          Take out the # in front of a suggestion if it names every such argument.",
        "",
        yaml.safe_dump({"servers": servers}, sort_keys=False, allow_unicode=True),
        "tools:" if tools else "tools: {}",
    ]
    for name, definition in tools.items():
        label, remark = ready.get(name) or draft(definition)
        lines.append(f"  {json.dumps(name)}:" + ("" if name in ready else "  # DRAFT"))
        for key, value in label.items():
            # A list holds names that the server chose, so those are quoted.
            shown = value if isinstance(value, str) else json.dumps(value)
            lines.append(f"    {key}: {shown}")
        if remark:
            lines.append(f"    # {_one_line(remark)}")
    return "\n".join(lines) + "\n"


def _one_line(text: str) -> str:
    """Names come from the servers. None of them may end the comment and add a label."""
    return "".join(c if c.isprintable() else "?" for c in text)


async def _look(name: str, server: dict[str, Any]) -> Definitions | str:
    """The tools of one server, or why it cannot be used."""
    try:
        async with asyncio.timeout(START_SECONDS):
            config = Config.model_validate({"servers": {name: server}})
            async with open_tools(config) as tools:
                return tools.definitions()
    except TimeoutError:
        return f"it did not start within {START_SECONDS} seconds"
    except (ConfigError, ValueError) as error:
        return str(error).splitlines()[0]
    except BaseExceptionGroup:
        return "it did not start"


async def make_plan(app: App, state: Path) -> Plan:
    _, entries, _ = _servers_in(app.file)
    if OWN_NAME in entries:
        raise CannotSetUp(f"{app.name} already uses Sluice. To go back: sluice setup --undo")
    config_file = state / f"{_slug(app.name)}.yaml"
    if config_file.exists():
        raise CannotSetUp(f"{config_file} already exists. Move it away to start again.")
    secrets = Secrets(state / "keys")
    left_out: dict[str, str] = {}
    servers: dict[str, dict[str, Any]] = {}
    try:
        for name, entry in entries.items():
            if entry.get("disabled"):
                left_out[name] = "it is switched off"
                continue
            try:
                servers[name] = translate(name, entry, secrets)
            except ValueError as error:
                left_out[name] = str(error)
        found = await asyncio.gather(*(_look(name, server) for name, server in servers.items()))
        tools: Definitions = {}
        ready: dict[str, Label] = {}
        for name, result in zip(list(servers), found, strict=True):
            if isinstance(result, str):
                left_out[name] = result
                del servers[name]
            else:
                tools |= result
                ready |= ready_ones(servers[name], name, result)
        if not servers:
            reasons = "\n".join(f"  {name}: {why}" for name, why in left_out.items())
            raise CannotSetUp(f"{app.file} has no server that Sluice can use.\n{reasons}".rstrip())
        text = write_config(servers, tools, ready)
        Config.model_validate(yaml.safe_load(text)).check_against(
            {name: tool.get("inputSchema", {}) for name, tool in tools.items()}
        )
    except BaseException:
        forget(secrets.written)
        raise
    return Plan(app, config_file, text, tools, list(servers), left_out, secrets.written, set(ready))


def forget(keys: list[Path]) -> None:
    for file in keys:
        file.unlink(missing_ok=True)


def describe(plan: Plan) -> str:
    tools = yaml.safe_load(plan.text)["tools"]
    lines = [f"{plan.app.name}: {plan.app.file}", ""]
    for server in plan.protected:
        own = {n: t for n, t in tools.items() if n.startswith(server + SEPARATOR)}
        acting = [
            n.removeprefix(server + SEPARATOR) for n, t in own.items() if t["effect"] == "act"
        ]
        lines.append(f"  {server}: {len(own) - len(acting)} of {len(own)} tools only read")
        if drafted := len(own.keys() - plan.ready):
            lines.append(f"    labels to review: {drafted}")
        if acting:
            shown = ", ".join(map(_one_line, acting[:6])) + (", ..." if len(acting) > 6 else "")
            lines.append(f"    may need your yes: {shown}")
    if plan.left_out:
        lines += ["", "Not protected, because Sluice cannot run them. They stay as they are:"]
        lines += [f"  {_one_line(name)}: {_one_line(why)}" for name, why in plan.left_out.items()]
    if plan.new_keys:
        lines += ["", f"{len(plan.new_keys)} keys move to {plan.new_keys[0].parent}"]
    return "\n".join(lines)


def own_command() -> str:
    """Where the app finds Sluice. Apps often start without the user's PATH."""
    command = shutil.which(OWN_NAME) or shutil.which(sys.argv[0]) or sys.argv[0]
    if any(part.startswith(("archive-v", "environments-v")) for part in Path(command).parts):
        raise CannotSetUp(
            "Install Sluice first, because this copy is temporary:\n"
            "  uv tool install git+https://github.com/secretcloak/sluice"
        )
    return str(Path(command).absolute())


def _backup(file: Path) -> Path:
    return file.with_name(file.name + ".before-sluice")


def _replace(file: Path, data: dict[str, Any]) -> None:
    """Written beside the file first, so that a crash cannot leave half of it."""
    target = file.resolve()
    draft_file = target.with_name(target.name + ".sluice-tmp")
    draft_file.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    shutil.copymode(target, draft_file)
    draft_file.replace(target)


def apply(plan: Plan, command: str) -> None:
    """Write the configuration first and change the app last, so it never points at nothing."""
    plan.config_file.parent.mkdir(parents=True, exist_ok=True)
    plan.config_file.write_text(plan.text, encoding="utf-8")
    load_config(plan.config_file)
    save_pins(pin_file(plan.config_file), plan.pins)
    key, servers, data = _servers_in(plan.app.file)
    shutil.copy2(plan.app.file, _backup(plan.app.file))
    kept = {name: entry for name, entry in servers.items() if name not in plan.protected}
    own = {"command": command, "args": ["run", str(plan.config_file)]}
    _replace(plan.app.file, data | {key: {OWN_NAME: own} | kept})


def undo(file: Path) -> None:
    """Give the app its own servers back. Servers added since then stay."""
    backup = _backup(file)
    if not backup.exists():
        raise CannotSetUp(f"{file} was not changed by Sluice.")
    key, servers, data = _servers_in(file)
    _, before, _ = _servers_in(backup)
    added = {name: entry for name, entry in servers.items() if name != OWN_NAME}
    _replace(file, data | {key: before | added})
    backup.unlink()


def set_up(file: Path | None, state: Path, agrees: Callable[[str], bool]) -> int:
    app = find_app(file, known_apps(Path.home(), Path.cwd(), dict(os.environ)))
    command = own_command()
    print("Starting the tool servers to see what they offer ...", file=sys.stderr)
    plan = asyncio.run(make_plan(app, state))
    print(describe(plan))
    try:
        agreed = agrees(f"\nPut Sluice in front of these tools in {app.name}?")
        if agreed:
            apply(plan, command)
    except BaseException:
        forget(plan.new_keys)
        raise
    if not agreed:
        forget(plan.new_keys)
        print("Nothing was changed.")
        return 1
    print(f"Done. Restart {app.name}, and read the labels once: {plan.config_file}")
    print(f'To go back: sluice setup --undo "{app.file}"')
    return 0


def take_back(file: Path | None) -> int:
    apps = known_apps(Path.home(), Path.cwd(), dict(os.environ))
    changed = [app.file for app in apps if _backup(app.file).exists()]
    files = [file.expanduser().absolute()] if file else changed
    if len(files) != 1:
        names = "".join(f'\n  sluice setup --undo "{f}"' for f in files)
        raise CannotSetUp(f"Say which app should go back.{names}" if files else "Nothing to undo.")
    undo(files[0])
    print(f"{files[0]} has its own servers back. Restart the app.")
    return 0
