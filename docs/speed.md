# Speed, and why the engine is still Python

The plan had a step to rewrite the decision engine in Rust if measurements showed a need. They
did not. This page records the numbers, so the decision can be checked and taken again.

`uv run python benchmark/speed.py` repeats them. These are from a machine with 4 processor cores
that ran the agents, the tool server, Sluice and PostgreSQL at the same time. Each cell shows the
median, and in brackets the time that 95% of the calls stayed under.

## The engine alone

| session so far | remember a result | decide | mark what is saved |
| --- | ---: | ---: | ---: |
| 5 results of 2,000 letters | 1.7 ms (1.9) | 1.0 ms (1.0) | 2.3 ms (2.6) |
| 20 results of 5,000 letters | 4.4 ms (4.6) | 1.2 ms (1.3) | 2.3 ms (2.8) |
| 100 results of 5,000 letters | 4.3 ms (5.5) | 2.5 ms (3.1) | 2.8 ms (3.2) |
| 100 results of 20,000 letters | 15.8 ms (18.9) | 4.6 ms (5.1) | 3.1 ms (3.5) |

## Whole calls through the shared service

| agents at once | | time per call | calls per second |
| ---: | --- | ---: | ---: |
| 1 | without Sluice | 2 ms (2) | 590 |
| 1 | with Sluice | 6 ms (7) | 158 |
| 10 | without Sluice | 14 ms (21) | 674 |
| 10 | with Sluice | 77 ms (92) | 129 |
| 50 | without Sluice | 72 ms (114) | 660 |
| 50 | with Sluice | 404 ms (479) | 127 |

These agents call without a pause, which finds the limit. A real agent waits for its model between
two calls.

## What follows from it

- Sluice adds about 4 ms to a call. The engine and all its database work take about 1.3 ms of
  that. The rest is HTTP and MCP, which a faster engine would not change.
- One process handles about 125 calls a second. More processes can share the database, because a
  session belongs to one of them at a time.
- The first measurement found a real problem, and it was not the language. In a long session the
  engine read everything again for every call and took up to 0.6 seconds. Now it keeps what it
  already worked out, and the same call takes under 10 ms.

A second engine would have to agree with the first one in every case, or it would be a hole. That
cost is not worth a millisecond. Look at it again if decisions ever take longer than the rest of
the call.
