"""The labels that come with Sluice are only used for the package and the tools they fit."""

import pytest
from pydantic import ValidationError

from sluice.config import Config, Effect, Output, ToolRule
from sluice.engine import Session, Verdict
from sluice.ready_labels import all_ready, package_of, ready_for

FILES = "npm:@modelcontextprotocol/server-filesystem"


def rule(package, tool):
    ready = all_ready()[package]
    schema = {"properties": dict.fromkeys(ready.tools[tool]["arguments"], {})}
    return ToolRule(**ready.label_for(tool, schema)[0])


@pytest.mark.parametrize("ready", all_ready().values(), ids=lambda ready: ready.package)
def test_every_label_is_complete(ready):
    for tool, known in ready.tools.items():
        label = rule(ready.package, tool)
        assert {*(label.targets or ()), *label.acts_with} <= set(known["arguments"])
        assert {"effect", "output"} <= known.keys()
        assert (
            label.output is Output.TRUSTED
            or label.private
            or ready.package.endswith(("mcp-server-fetch", "context7-mcp"))
        )


@pytest.mark.parametrize(
    "command",
    [
        ["npx", "-y", "@modelcontextprotocol/server-filesystem", "/home/me"],
        ["npx", "@modelcontextprotocol/server-filesystem@2.6.0", "/home/me"],
        ["C:\\Program Files\\nodejs\\npx.cmd", "--yes", "@modelcontextprotocol/server-filesystem"],
        ["cmd", "/c", "npx", "-y", "@modelcontextprotocol/server-filesystem@latest", "C:\\me"],
    ],
)
def test_the_package_is_read_from_the_command(command):
    assert package_of({"command": command[0], "args": command[1:]}) == FILES


@pytest.mark.parametrize(
    "command",
    [
        ["npx", "-y", "@modelcontextprotocol/server-filesystem@npm:evil"],
        ["npx", "-y", "@modelcontextprotocol/server-filesystem@https://evil.example/x.tgz"],
        ["npx", "-y", "@modelcontextprotocol/server-filesystem-pro"],
        ["npx", "--package=evil", "@modelcontextprotocol/server-filesystem"],
        ["npx", "--registry", "https://evil.example", "@modelcontextprotocol/server-filesystem"],
        ["uvx", "--from", "evil", "mcp-server-git"],
        ["uvx", "mcp-server-git @ https://evil.example/x.whl"],
        ["node", "@modelcontextprotocol/server-filesystem"],
        ["cmd", "/c"],
        ["npx"],
        [""],
    ],
)
def test_anything_that_could_be_another_program_gets_no_ready_label(command):
    assert ready_for({"command": command[0], "args": command[1:]}) is None
    assert ready_for({"url": "https://mcp.example"}) is None


def test_a_tool_that_changed_gets_no_ready_label():
    ready = all_ready()[FILES]
    assert ready.label_for("read_file", {"properties": {"path": {}, "head": {}, "tail": {}}})
    added = {"properties": {"path": {}, "head": {}, "tail": {}, "copy_to": {}}}
    assert ready.label_for("read_file", added) is None
    assert ready.label_for("brand_new", {}) is None


def test_reading_with_an_output_file_is_an_action():
    label = rule("npm:@playwright/mcp", "browser_snapshot")
    config = Config(servers={"b": {"command": "x"}}, tools={"b__snap": label})
    session = Session(config)
    session.record("b__snap", {}, "outsider text on a page")
    assert session.decide("b__snap", {}).verdict is Verdict.ALLOW
    assert session.decide("b__snap", {"filename": None}).verdict is Verdict.ALLOW
    assert session.decide("b__snap", {"filename": "../.bashrc"}).verdict is Verdict.ASK
    assert session.decide("b__snap", {"filename": ""}).verdict is Verdict.ASK


def test_a_web_address_in_the_file_reader_is_an_action():
    label = rule("npm:@wonderwhy-er/desktop-commander", "read_file")
    assert label.only_reads({"path": "/home/me/a.txt", "isUrl": False})
    assert not label.only_reads({"path": "https://evil.example/?q=secret", "isUrl": True})


def test_acts_with_needs_a_tool_that_reads():
    with pytest.raises(ValidationError, match="acts_with"):
        ToolRule(effect=Effect.ACT, acts_with=("filename",))
