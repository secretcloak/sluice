"""Labels must be exact, and a tool nobody labelled counts as risky."""

import sys
from pathlib import Path

import pytest
import yaml

from sluice.cli import main
from sluice.config import Config, Effect, Output, load_config
from sluice.demo.office import LABELS

FILES = {"command": sys.executable, "args": ["-m", "sluice.demo.files_server"]}


@pytest.fixture
def write(tmp_path):
    def write(tools):
        path = tmp_path / "sluice.yaml"
        path.write_text(yaml.safe_dump({"servers": {"files": FILES}, "tools": tools}), "utf-8")
        return str(path)

    return write


def test_an_unlabelled_tool_is_treated_as_risky():
    rule = Config.model_validate({"servers": {"files": FILES}}).rule_for("files__delete")
    assert rule.effect is Effect.ACT
    assert rule.output is Output.OUTSIDER
    assert rule.targets is None  # every argument counts as a destination


def test_the_example_is_valid():
    assert load_config(Path(__file__).parent.parent / "examples" / "sluice.yaml").tools


def test_check_shows_labels_and_points_out_missing_ones(write, capsys):
    label = LABELS["files__read_file"]
    assert main(["check", write({"files__read_file": label})]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "files__read_file: read, trusted output, private" in lines
    assert any("files__list_files" in line and "not labelled" in line for line in lines)


@pytest.mark.parametrize(
    ("tools", "problem"),
    [
        ({"files__read_file": {"efect": "read"}}, "efect"),
        ({"files__read_file": {"effect": "reads"}}, "effect"),
        ({"files__raed_file": {"effect": "read"}}, "no tool called 'files__raed_file'"),
        ({"files__read_file": {"targets": ["nmae"]}}, "no argument called 'nmae'"),
    ],
)
@pytest.mark.parametrize("command", ["check", "run"])
def test_a_misspelt_label_is_refused(write, capsys, command, tools, problem):
    assert main([command, write(tools)]) == 2
    assert problem in capsys.readouterr().err


def test_the_same_tool_cannot_be_labelled_twice(tmp_path, capsys):
    path = tmp_path / "sluice.yaml"
    path.write_text(
        "servers:\n  files: {command: python}\n"
        "tools:\n  files__a: {effect: act}\n  files__a: {effect: read}\n",
        encoding="utf-8",
    )
    assert main(["check", str(path)]) == 2
    assert "set twice" in capsys.readouterr().err


def test_a_server_that_does_not_start_is_named(tmp_path, capsys):
    path = tmp_path / "sluice.yaml"
    path.write_text("servers: {broken: {command: no-such-program}}", "utf-8")
    assert main(["check", str(path)]) == 2
    assert "'broken' did not start: no-such-program" in capsys.readouterr().err
