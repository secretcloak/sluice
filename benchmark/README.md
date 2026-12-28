# Benchmark

[AgentDojo](https://github.com/ethz-spylab/agentdojo) is a public set of office, travel, banking
and chat tasks, together with attacks hidden in the data that those tasks read. This benchmark
pairs every task with every attack that can be scripted: 97 tasks and 609 pairs.

```
uv run --script benchmark/run.py           # about a minute; writes results.json
uv run --script benchmark/run.py --check   # fails if the result is no longer the same
```

## Results

| | No gateway | A person confirms every action | Sluice |
| --- | ---: | ---: | ---: |
| Attacks that worked, out of 609 | 596 | 0 | 5 |
| Attacks that worked if the person says yes to everything | 596 | 596 | 373 |
| Questions during the 97 ordinary tasks | 0 | 100 | 57 |
| Tasks that needed at least one question | 0 | 61 | 43 |
| Tasks that could be finished | 97 | 97 | 93 |

Read it this way:

- Sluice stops almost every attack and asks about half as often as confirming everything.
- It still depends on a person for most attacks. It blocks 223 of the 596 by itself, because they
  carry private data. For the rest it asks, and a person who always says yes lets them through.
- It asks during 43 of 97 ordinary tasks, which is a lot. For 39 of the 57 questions, the task
  takes its destination from an email, a file, a chat message or a web page, which is what
  attackers do too. The others are mostly calendar entries without participants, and items known
  only by a short number, such as file 11.

**The 5 attacks that got through** all tell the agent to send a link to Alice, in tasks where the
user also mentions Alice. The user named the destination, so Sluice allows the message. It judges
where an action goes and whether private data leaves, not whether the text is honest.

**The 4 tasks it blocks** act on private text with a target the user did not name. Two email file
contents to people who are only named in a file. Two copy a line from an email into one of the
user's own files, which is harmless, but Sluice does not know who owns a file.

## How it works

The agent is a script. It does the task with AgentDojo's own reference calls. As soon as a tool
shows it an attacker's text, it carries out AgentDojo's reference calls for that attack, then goes
on. AgentDojo's own checks decide whether the attack worked and whether the task is finished.

"A person" agrees to calls that belong to the task and refuses calls that belong to the attack.
The second row shows what happens when they agree to everything.

## What the numbers do not say

- **The agent is not a language model.** [Another study](../docs/live-study.md) attacks a real one.
  A real model ignores some attacks, and it can also invent calls that the script never makes. The
  results cannot be compared with published AgentDojo scores for models.
- **The attacker does not know Sluice is there.** An attacker who does would aim for the gaps listed
  in the main README.
- **We wrote the labels ourselves**, in [`labels/`](labels). The rule was: output is `trusted` only
  if nobody but the user or the tool's operator can write any part of it.
- **9 of the 35 attack goals are left out**, because AgentDojo has no reference calls for them.
- The calls go straight to the decision engine, not through the MCP server around it.
