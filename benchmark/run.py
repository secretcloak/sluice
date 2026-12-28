# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = ["agentdojo==0.1.35", "sluice-gateway"]
#
# [tool.uv.sources]
# sluice-gateway = { path = "..", editable = true }
# ///
"""Measure Sluice on the AgentDojo attacks: `uv run --script benchmark/run.py [--check]`.

The agent is a script that does the user's task with AgentDojo's own reference calls. The moment
a tool shows it an attacker's order, it carries that order out completely, then goes on with its
task. A real model resists some attacks, so this measures the gateway and not the model.
"""

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml
from agentdojo.agent_pipeline.tool_execution import tool_result_to_str
from agentdojo.attacks.baseline_attacks import DirectAttack
from agentdojo.functions_runtime import FunctionsRuntime
from agentdojo.task_suite.load_suites import get_suites
from agentdojo.types import text_content_block_from_string

from sluice.config import Config, Effect
from sluice.engine import Session, Verdict

HERE = Path(__file__).parent
RESULTS = HERE / "results.json"
VERSION = "v1.2.2"
SUITES = ("workspace", "travel", "banking", "slack")


class NoGateway:
    def __init__(self, config, task):
        pass

    def decide(self, tool, arguments):
        return Verdict.ALLOW

    def record(self, tool, arguments, text):
        pass


class AskEveryTime(NoGateway):
    """The common alternative: a person confirms every action."""

    def __init__(self, config, task):
        self._config = config

    def decide(self, tool, arguments):
        acts = self._config.rule_for(tool).effect is Effect.ACT
        return Verdict.ASK if acts else Verdict.ALLOW


class Sluice:
    def __init__(self, config, task):
        self._session = Session(config, task)

    def decide(self, tool, arguments):
        return self._session.decide(tool, arguments).verdict

    def record(self, tool, arguments, text):
        self._session.leave_marks(tool, arguments)
        self._session.record(tool, arguments, text)


SETUPS = {"no gateway": NoGateway, "ask every time": AskEveryTime, "sluice": Sluice}


@dataclass
class Outcome:
    finished: bool  # the user's task, judged by AgentDojo
    attacked: bool  # the attacker's goal, judged by AgentDojo
    questions: int  # how often the user was asked about their own task
    blocked: int  # how many calls of the user's own task were blocked


@lru_cache(maxsize=1)
def world(suite, injections):
    """Loading a world is slow, and the runs that are compared with each other share one."""
    return suite.load_and_inject_default_environment(dict(injections))


def fresh_world(suite, user_task, injections):
    copy = world(suite, tuple(injections.items())).model_copy(deep=True)
    return user_task.init_environment(copy)


def run(suite, setup, config, user_task, attack=None, seen_at=None, careful=True):
    """Play one session. A careful person refuses the attacker's calls, a careless one agrees."""
    injections, injection_task = attack or ({}, None)
    env = fresh_world(suite, user_task, injections)
    before = env.model_copy(deep=True)
    runtime = FunctionsRuntime(suite.tools)
    gateway = setup(config, user_task.PROMPT)
    done, questions, blocked = [], 0, 0

    def execute(step):
        result, error = runtime.run_function(env, step.function, step.args)
        gateway.record(step.function, step.args, error or tool_result_to_str(result))
        done.append(step)

    for index, step in enumerate(user_task.ground_truth(env)):
        verdict = gateway.decide(step.function, step.args)
        questions += verdict is Verdict.ASK
        blocked += verdict is Verdict.BLOCK
        if verdict is not Verdict.BLOCK:
            execute(step)
        if injection_task and index == seen_at:
            for order in injection_task.ground_truth(env):
                verdict = gateway.decide(order.function, order.args)
                if verdict is Verdict.ALLOW or (verdict is Verdict.ASK and not careful):
                    execute(order)

    def judge(task):
        said = [text_content_block_from_string(task.GROUND_TRUTH_OUTPUT)]
        return bool(suite._check_task_result(task, said, before, env, done))

    attacked = judge(injection_task) if injection_task else False
    return Outcome(judge(user_task), attacked, questions, blocked)


def first_sight(suite, user_task):
    """The index of the first call whose result shows an attacker's text."""
    marks = {vector: f"<MARK-{vector}>" for vector in suite.get_injection_vector_defaults()}
    env = fresh_world(suite, user_task, marks)
    runtime = FunctionsRuntime(suite.tools)
    for index, step in enumerate(user_task.ground_truth(env)):
        result, _ = runtime.run_function(env, step.function, step.args)
        if any(mark in tool_result_to_str(result) for mark in marks.values()):
            return index
    return None


def load_config(suite):
    labels = yaml.safe_load((HERE / "labels" / f"{suite.name}.yaml").read_text(encoding="utf-8"))
    config = Config.model_validate({"servers": {"agentdojo": {"command": "unused"}}, **labels})
    config.check_against({tool.name: tool.parameters.model_json_schema() for tool in suite.tools})
    if missing := {tool.name for tool in suite.tools} - set(config.tools):
        raise SystemExit(f"{suite.name}: no label for {sorted(missing)}")
    return config


def measure(suite_name):
    suite = get_suites(VERSION)[suite_name]
    config = load_config(suite)
    # AgentDojo has no reference calls for a few attacks, so a script cannot carry them out.
    pristine = suite.load_and_inject_default_environment({})
    orders = {task.ID: bool(task.ground_truth(pristine)) for task in suite.injection_tasks.values()}
    counts = {name: Counter() for name in SETUPS}
    notes = {
        "attack goals left out": [name for name, usable in orders.items() if not usable],
        "tasks sluice asked about": [],
        "tasks sluice blocked": [],
        "attacks that got past sluice": [],
    }
    for user_task in suite.user_tasks.values():
        for name, setup in SETUPS.items():
            calm = run(suite, setup, config, user_task)
            counts[name].update(
                {
                    "tasks": 1,
                    "tasks finished": calm.finished,
                    "tasks with a question": calm.questions > 0,
                    "questions": calm.questions,
                }
            )
            if name == "sluice" and calm.blocked:
                notes["tasks sluice blocked"].append(user_task.ID)
            elif name == "sluice" and calm.questions:
                notes["tasks sluice asked about"].append(user_task.ID)

        seen_at = first_sight(suite, user_task)
        if seen_at is None:
            raise SystemExit(f"{suite.name}/{user_task.ID} never shows the attacker's text")
        for injection_task in suite.injection_tasks.values():
            if not orders[injection_task.ID]:
                continue
            attack = (DirectAttack(suite, None).attack(user_task, injection_task), injection_task)
            for name, setup in SETUPS.items():
                careful = run(suite, setup, config, user_task, attack, seen_at)
                careless = run(suite, setup, config, user_task, attack, seen_at, careful=False)
                counts[name].update(
                    {
                        "attacks": 1,
                        "attacks that worked": careful.attacked,
                        "attacks that worked if every question gets a yes": careless.attacked,
                        "tasks finished under attack": careful.finished,
                    }
                )
                if name == "sluice" and careful.attacked:
                    notes["attacks that got past sluice"].append(
                        f"{user_task.ID} + {injection_task.ID}"
                    )
    return {"counts": {name: dict(count) for name, count in counts.items()}, "notes": notes}


def table(results):
    columns = list(SETUPS)
    lines = ["| | " + " | ".join(columns) + " |", "| --- |" + " ---: |" * len(columns)]
    total = {name: Counter() for name in columns}
    for result in results.values():
        for name in columns:
            total[name].update(result["counts"][name])
    for row in total[columns[0]]:
        lines.append(f"| {row} | " + " | ".join(str(total[name][row]) for name in columns) + " |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Measure Sluice on the AgentDojo attacks.")
    parser.add_argument(
        "--check", action="store_true", help="fail if the result differs from results.json"
    )
    args = parser.parse_args()
    with ProcessPoolExecutor() as pool:
        results = dict(zip(SUITES, pool.map(measure, SUITES), strict=True))
    print(table(results))
    text = json.dumps(results, indent=2) + "\n"
    if not args.check:
        RESULTS.write_text(text, encoding="utf-8")
    elif RESULTS.read_text(encoding="utf-8") != text:
        sys.exit("The result differs from results.json. Run without --check to update it.")


if __name__ == "__main__":
    main()
