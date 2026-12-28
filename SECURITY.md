# Security

Sluice is a young project and has not been reviewed by an independent security team. Do not make
it the only protection for data that matters.

**Found a way past it?** Please report it privately through
[a security advisory](https://github.com/secretcloak/sluice/security/advisories/new), with the
labels and the sequence of calls that get through.

These are known and described in the README, so they do not need a private report:

- private data that is reworded, translated or sent a few characters at a time
- a misleading message to a destination that the user named
- an order that is saved in one session and read in another
- an agent that can run commands under the account that gives approvals
