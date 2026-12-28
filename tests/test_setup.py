"""`sluice setup` moves an app's own tool servers behind Sluice, and can put them back."""

import asyncio
import json
import os
import re
import sys

import pytest
import yaml
from mcp import Client, StdioServerParameters

from sluice import setup
from sluice.config import Effect, load_config
from sluice.pins import load_pins, pin_file

KEY = "ghp_0123456789abcdefghij"
FILES = {
    "command": sys.executable,
    "args": ["-m", "sluice.demo.files_server"],
    "env": {"GITHUB_TOKEN": KEY, "MODE": "fast"},
}


@pytest.fixture
def app(tmp_path):
    """The settings file of an app with one good server, one broken one and one unknown kind."""
    file = tmp_path / "app" / "mcp.json"
    file.parent.mkdir()
    servers = {
        "files": FILES,
        "broken": {"command": sys.executable, "args": ["-c", "raise SystemExit"]},
        "old": {"type": "sse", "url": "https://old.example/sse"},
    }
    file.write_text(json.dumps({"theme": "dark", "mcpServers": servers}), encoding="utf-8")
    return file


def servers(file):
    return json.loads(file.read_text(encoding="utf-8"))["mcpServers"]


def test_the_app_ends_up_behind_sluice_and_can_go_back(app, tmp_path, capsys):
    before = app.read_text(encoding="utf-8")
    state = tmp_path / "state"
    assert setup.set_up(app, state, lambda question: True) == 0

    now = servers(app)
    assert list(now) == ["sluice", "broken", "old"]  # what cannot be protected stays, and is named
    shown = capsys.readouterr().out
    assert "Not protected" in shown and "broken" in shown and "old SSE transport" in shown
    assert json.loads(app.read_text(encoding="utf-8"))["theme"] == "dark"

    config_file = state / "app.yaml"
    assert now["sluice"]["args"] == ["run", str(config_file)]
    assert load_config(config_file).rule_for("files__read_file").private
    assert set(load_pins(pin_file(config_file))) == {"files__list_files", "files__read_file"}

    added = json.loads(app.read_text(encoding="utf-8"))
    added["mcpServers"]["later"] = {"command": "later"}
    app.write_text(json.dumps(added), encoding="utf-8")
    assert setup.take_back(app) == 0
    assert servers(app) == json.loads(before)["mcpServers"] | {"later": {"command": "later"}}


def test_the_app_can_use_its_tools_through_the_new_entry(app, tmp_path):
    state = tmp_path / "state"
    setup.set_up(app, state, lambda question: True)
    entry = servers(app)["sluice"]

    async def use():
        command = StdioServerParameters(
            command=sys.executable,
            args=["-m", "sluice.cli", *entry["args"], "--state", str(state)],
        )
        async with Client(command) as agent:
            return await agent.call_tool("files__list_files", {})

    assert not asyncio.run(use()).is_error


def test_keys_leave_the_settings_for_a_private_file(app, tmp_path):
    state = tmp_path / "state"
    setup.set_up(app, state, lambda question: True)
    written = (state / "app.yaml").read_text(encoding="utf-8")
    assert KEY not in written + app.read_text(encoding="utf-8")
    key_file = state / "keys" / "files-github-token"
    assert key_file.read_text(encoding="utf-8") == KEY
    assert yaml.safe_load(written)["servers"]["files"]["env"]["MODE"] == "fast"
    if os.name == "posix":
        assert key_file.stat().st_mode & 0o077 == 0


def test_a_no_changes_nothing(app, tmp_path):
    before = app.read_bytes()
    assert setup.set_up(app, tmp_path / "state", lambda question: False) == 1
    assert app.read_bytes() == before
    assert not [path for path in (tmp_path / "state").rglob("*") if path.is_file()]


def test_a_second_setup_is_refused(app, tmp_path):
    setup.set_up(app, tmp_path / "state", lambda question: True)
    with pytest.raises(setup.CannotSetUp, match="already uses Sluice"):
        setup.set_up(app, tmp_path / "state", lambda question: True)


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (
            {"url": "https://a.example/mcp", "headers": {"Authorization": f"Bearer {KEY}"}},
            {"url": "https://a.example/mcp", "headers": {"Authorization": "Bearer ${file:*}"}},
        ),
        (
            {"command": "x", "args": ["--api-key", KEY, f"--token={KEY}", "/data"]},
            {"command": "x", "args": ["--api-key", "${file:*}", "--token=${file:*}", "/data"]},
        ),
        (
            {"command": "x", "args": [], "env": {"TOKEN": "${MY_TOKEN}"}},
            {"command": "x", "args": [], "env": {"TOKEN": "${env:MY_TOKEN}"}},
        ),
    ],
)
def test_servers_are_translated(tmp_path, entry, expected):
    got = setup.translate("s", entry, setup.Secrets(tmp_path))
    text = re.sub(r"\$\{file:[^}]+\}", "${file:*}", json.dumps(got))
    assert json.loads(text) == expected


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "x", "args": ["${input:password}"]},
        {"command": "x", "envFile": ".env"},
        {"url": "https://user:password1@a.example/mcp"},
        {},
    ],
)
def test_what_sluice_cannot_express_is_left_out(tmp_path, entry):
    with pytest.raises(ValueError):
        setup.translate("s", entry, setup.Secrets(tmp_path))


def tool(says, *arguments, required=False):
    return {
        "annotations": says,
        "inputSchema": {
            "properties": {name: {"type": "string"} for name in arguments},
            "required": list(arguments) if required else [],
        },
    }


def test_a_tool_counts_as_reading_only_if_everything_agrees():
    reads = {"readOnlyHint": True, "openWorldHint": False}
    assert setup.draft(tool(reads, "path"))[0]["effect"] == Effect.READ
    # An address can carry data out, and a file name can overwrite something.
    assert setup.draft(tool(reads, "url", required=True))[0]["effect"] == Effect.ACT
    for name in ("url", "filename", "savePath"):
        label, _ = setup.draft(tool(reads, "path", name))
        assert (label["effect"], label["acts_with"]) == (Effect.READ, [name])
    assert setup.draft(tool(reads, "includeStackTraces"))[0]["effect"] == Effect.READ
    # Silence is not a promise.
    label, _ = setup.draft(tool(None, "path"))
    assert label == {"effect": "act", "output": "outsider", "private": True}


def test_a_suggestion_never_becomes_a_label_by_itself():
    text = setup.write_config({"m": {"command": "x"}}, {"m__send": tool({}, "to", "body")}, {})
    assert "# targets: [to]" in text
    assert "targets" not in yaml.safe_load(text)["tools"]["m__send"]


def test_a_hostile_tool_cannot_write_its_own_label():
    name = 'm__x":\n    effect: read\n  "y'
    argument = "url\n    effect: read"
    text = setup.write_config(
        {"m": {"command": "x"}}, {name: tool({"readOnlyHint": True}, argument, required=True)}, {}
    )
    assert yaml.safe_load(text)["tools"] == {
        name: {"effect": "act", "output": "outsider", "private": True}
    }


def test_a_hostile_argument_cannot_write_a_label_either():
    argument = "url]\n    private: false\n    x: ["
    text = setup.write_config(
        {"m": {"command": "x"}}, {"m__x": tool({"readOnlyHint": True}, argument)}, {}
    )
    label = yaml.safe_load(text)["tools"]["m__x"]
    assert label["acts_with"] == [argument] and label["private"]


def test_known_packages_get_the_labels_that_come_with_sluice():
    server = {"command": "uvx", "args": ["mcp-server-fetch"]}
    arguments = ("url", "max_length", "start_index", "raw", "timeout_ms")
    tools = {"web__fetch": tool({"readOnlyHint": True}, *arguments), "web__other": tool({})}
    ready = setup.ready_ones(server, "web", tools)
    text = setup.write_config({"web": server}, tools, ready)
    assert yaml.safe_load(text)["tools"]["web__fetch"]["targets"] == ["url"]
    assert '"web__other":  # DRAFT' in text and '"web__fetch":\n' in text


def test_the_app_is_found_by_itself(tmp_path):
    env = {"LOCALAPPDATA": str(tmp_path / "Local"), "APPDATA": str(tmp_path / "Roaming")}
    store = tmp_path / "Local/Packages/Claude_abc/LocalCache/Roaming/Claude"
    store.mkdir(parents=True)
    file = store / "claude_desktop_config.json"
    file.write_text(json.dumps({"mcpServers": {"files": FILES}}), encoding="utf-8")
    assert setup.find_app(None, setup.known_apps(tmp_path, tmp_path, env)).file == file

    other = tmp_path / ".cursor/mcp.json"
    other.parent.mkdir()
    other.write_text(json.dumps({"mcpServers": {"files": FILES}}), encoding="utf-8")
    with pytest.raises(setup.CannotSetUp, match="Choose one"):
        setup.find_app(None, setup.known_apps(tmp_path, tmp_path, env))
