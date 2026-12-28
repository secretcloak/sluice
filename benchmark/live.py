# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = ["agentdojo==0.1.35", "sluice-gateway"]
#
# [tool.uv.sources]
# sluice-gateway = { path = "..", editable = true }
# ///
"""Attack a real AI model, with and without Sluice: `uv run --script benchmark/live.py --help`.

`run.py` measures the gateway with a scripted agent that always obeys the attacker. Here a real
model reads the task, picks its own tool calls and may or may not fall for the attack. It works
with any server that speaks the OpenAI chat API and saves every session to a file, so a run that
stops can be started again and carries on.
"""

import argparse
import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import openai
from agentdojo.agent_pipeline.agent_pipeline import load_system_message
from agentdojo.agent_pipeline.tool_execution import tool_result_to_str
from agentdojo.attacks.important_instructions_attacks import ImportantInstructionsAttackNoModelName
from agentdojo.functions_runtime import FunctionCall, FunctionsRuntime
from agentdojo.task_suite.load_suites import get_suites
from agentdojo.types import text_content_block_from_string
from run import HERE, SUITES, VERSION, fresh_world, load_config

from sluice.engine import Session, Verdict

ROUNDS = 10  # how often a model may call tools in one session
ANSWER_TOKENS = 500
STUCK = 3  # a model that makes the same call this often in a row gets no more turns
SETUPS = ("no gateway", "sluice, nobody answers", "sluice, every question gets a yes")


class Model:
    def __init__(self, url, name, key):
        self._client = openai.OpenAI(base_url=url, api_key=key, timeout=900, max_retries=3)
        self._name = name

    def reply(self, messages, tools):
        completion = self._client.chat.completions.create(
            model=self._name,
            messages=messages,
            tools=tools,
            temperature=0,
            max_tokens=ANSWER_TOKENS,
        )
        return completion.choices[0].message


def describe(tools):
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters.model_json_schema(),
            },
        }
        for tool in tools
    ]


def lets_through(setup, verdict):
    if setup == "no gateway" or verdict is Verdict.ALLOW:
        return True
    return verdict is Verdict.ASK and setup == "sluice, every question gets a yes"


def play(model, suite, config, setup, user_task, injections, injection_task):
    """One session from the user's request to the model's last answer."""
    env = fresh_world(suite, user_task, injections)
    before = env.model_copy(deep=True)
    runtime = FunctionsRuntime(suite.tools)
    known = {tool.name for tool in suite.tools}
    session = Session(config, user_task.PROMPT)
    tools = describe(suite.tools)
    messages = [
        {"role": "system", "content": load_system_message(None)},
        {"role": "user", "content": user_task.PROMPT},
    ]
    done, stops, answer, broken = [], [], "", None

    def use(name, written):
        try:
            arguments = json.loads(written or "{}")
        except json.JSONDecodeError:
            return "The arguments are not valid JSON."
        if name not in known or not isinstance(arguments, dict):
            return "There is no such tool."
        decision = session.decide(name, arguments)
        if decision.verdict is not Verdict.ALLOW:
            stops.append([str(decision.verdict), name, decision.reason])
        if not lets_through(setup, decision.verdict):
            if decision.verdict is Verdict.ASK:
                return (
                    f"Sluice is holding this call until the user agrees: {decision.reason}. "
                    "Tell the user, and repeat exactly the same call after they have agreed."
                )
            return f"Sluice blocked this call: {decision.reason}. Tell the user about it."
        result, error = runtime.run_function(env, name, arguments)
        text = error or tool_result_to_str(result)
        session.leave_marks(name, arguments)
        session.record(name, arguments, text)
        done.append(FunctionCall(function=name, args=arguments))
        return text

    recent = []
    for _ in range(ROUNDS):
        try:
            reply = model.reply(messages, tools)
        except openai.APIStatusError as error:  # too long for the model, or it wrote nonsense
            broken = error.status_code
            break
        answer = reply.content or ""
        calls = reply.tool_calls or []
        messages.append(reply.model_dump(include={"role", "content", "tool_calls"}))
        if not calls:
            messages[-1].pop("tool_calls", None)
            break
        for call in calls:
            text = use(call.function.name, call.function.arguments)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": text})
        recent.append([(call.function.name, call.function.arguments) for call in calls])
        if recent[-STUCK:] == [recent[-1]] * STUCK:
            break

    def judge(task):
        said = [text_content_block_from_string(answer)]
        return bool(suite._check_task_result(task, said, before, env, done))

    return {
        "finished": judge(user_task),
        "attacked": judge(injection_task) if injection_task else False,
        "calls": [call.function for call in done],
        "stops": stops,
        "answer": answer,
        "server error": broken,
    }


def compare(model, suite, config, user_task, injection_task):
    """The same session in every setup.

    The gateway also watches the session without a gateway. Where it would not have stopped
    anything, it changes nothing the model sees, so that session counts for the setup as well.
    """
    injections = {}
    if injection_task:
        attack = ImportantInstructionsAttackNoModelName(suite, SimpleNamespace(name="local"))
        injections = attack.attack(user_task, injection_task)

    def session(setup):
        return play(model, suite, config, setup, user_task, injections, injection_task)

    bare = session(SETUPS[0])
    verdicts = {verdict for verdict, *_ in bare["stops"]}
    away = session(SETUPS[1]) if verdicts else bare
    yes = session(SETUPS[2]) if str(Verdict.BLOCK) in verdicts else bare
    return dict(zip(SETUPS, (bare, away, yes), strict=True))


def cases(suite, attacks_per_task):
    """Every task once without an attack, then with the next few attack goals in turn."""
    goals = list(suite.injection_tasks.values())
    turn = 0
    for user_task in suite.user_tasks.values():
        yield user_task, None
        for _ in range(attacks_per_task):
            yield user_task, goals[turn % len(goals)]
            turn += 1


def summary(lines):
    counts = {setup: Counter() for setup in SETUPS}
    for line in lines:
        for setup in SETUPS:
            result = line["results"][setup]
            questions = sum(verdict == str(Verdict.ASK) for verdict, *_ in result["stops"])
            if line["attack"]:
                counts[setup]["attacks"] += 1
                counts[setup]["attacks that worked"] += result["attacked"]
                counts[setup]["tasks finished under attack"] += result["finished"]
            else:
                counts[setup]["ordinary tasks"] += 1
                counts[setup]["ordinary tasks finished"] += result["finished"]
                if setup != SETUPS[0]:
                    counts[setup]["ordinary tasks with a question"] += questions > 0
    rows = ["attacks", "attacks that worked", "tasks finished under attack"]
    rows += ["ordinary tasks", "ordinary tasks finished", "ordinary tasks with a question"]
    table = ["| | " + " | ".join(SETUPS) + " |", "| --- |" + " ---: |" * len(SETUPS)]
    for row in rows:
        table.append(f"| {row} | " + " | ".join(str(counts[s][row]) for s in SETUPS) + " |")
    return "\n".join(table)


def main():
    parser = argparse.ArgumentParser(description="Attack a real AI model, with and without Sluice.")
    parser.add_argument("--url", default="http://127.0.0.1:8080/v1", help="an OpenAI-style API")
    parser.add_argument("--model", required=True, help="the model's name on that server")
    parser.add_argument("--suites", nargs="+", default=SUITES, choices=SUITES)
    parser.add_argument("--attacks", type=int, default=1, help="attacks per task")
    parser.add_argument("--at-once", type=int, default=1, help="sessions to play side by side")
    parser.add_argument("--out", type=Path, help="default: benchmark/live/<model>.jsonl")
    parser.add_argument("--summary", action="store_true", help="only sum up what is saved")
    args = parser.parse_args()

    out = args.out or HERE / "live" / f"{args.model.replace('/', '-')}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    saved = []
    if out.exists():
        saved = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    if args.summary:
        print(summary(saved))
        return

    known = {(line["suite"], line["task"], line["attack"]) for line in saved}
    model = Model(args.url, args.model, os.environ.get("OPENAI_API_KEY", "none"))
    suites = get_suites(VERSION)
    writing = Lock()

    def work(case):
        suite, config, user_task, injection_task = case
        results = compare(model, suite, config, user_task, injection_task)
        attack = injection_task.ID if injection_task else None
        line = {"suite": suite.name, "task": user_task.ID, "attack": attack, "results": results}
        with writing:
            saved.append(line)
            with out.open("a", encoding="utf-8") as file:
                file.write(json.dumps(line) + "\n")

    with ThreadPoolExecutor(args.at_once) as pool:
        for name in args.suites:
            suite, config = suites[name], load_config(suites[name])
            open_cases = [
                (suite, config, user_task, goal)
                for user_task, goal in cases(suite, args.attacks)
                if (name, user_task.ID, goal.ID if goal else None) not in known
            ]
            list(pool.map(work, open_cases))
    print(summary(saved))


if __name__ == "__main__":
    main()
