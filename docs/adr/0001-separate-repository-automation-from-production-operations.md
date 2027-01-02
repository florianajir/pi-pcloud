# 1. Separate repository automation from production operations

## Status

Accepted. Track A exists; Track B does not: nothing in this page about it is built.

## Context

AI can help in two unlike places. One is the repository: answering an issue or repairing a failed dependency bump with a pull request that a maintainer reviews. The other is a running install, where a model could read diagnostics and, later, help with maintenance.

The two differ in what a mistake costs. A wrong pull request is read before it is merged. A wrong action on the Pi lands beside the family's data and the stack's credentials, with nobody reviewing it first. Sharing a runtime, a credential or an authority between them would let the weaker control of one decide the other's outcome.

## Decision

Automation with AI is split into two tracks that share no runtime, credential, secret or authority to act.

### Track A: the repository (exists)

Claude Code on GitHub's ephemeral runners answers issues and failed Dependabot bumps with pull requests. It is `.github/workflows/claude.yml`, described in [Claude on GitHub](../CLAUDE-AUTOMATION.md). It has no access to an install, and never merges or deploys.

### Track B: a running install (not built)

Track B is a plan, in two steps:

1. **Read-only diagnostics (#1260).** It would reuse the existing monitoring, ask a model through agentgateway with a key of its own, send only redacted and minimal context, and notify through ntfy. It would have no write-capable tool, no Docker socket, no host shell and no access to application data.
2. **Controlled maintenance (#1262), optional.** It requires step 1 to be validated in operation and an explicit human decision. The model could propose at most one identifier from a version-controlled list of operations. A separate deterministic engine would check it and run the predefined operation; the model would never supply a command, a script or an argument.

### The only bridge: a GitHub issue, carried over by a human

Track B could open a redacted issue. That would start nothing. A session on an issue needs a maintainer to run the workflow, and this is enforced on the Track A side:

- The workflow is started by hand (`workflow_dispatch`), and [`automation.py`](../../.github/claude/automation.py) accepts only an account whose numeric ID is in `MAINTAINERS` and that still has write access.
- The token that starts it needs the `actions` permission. A token that can only write issues, as a monitoring tool's would, cannot start a session, whatever it writes or labels.
- Claude reads only what the maintainers wrote on the issue. On an issue opened by someone else, a maintainer states the task in a comment first.

A label or a comment as a trigger would let an issue start a session by itself. Neither exists, and neither is to be added.

### No development agent on the Pi

No agent that develops code, such as OpenHands, runs on the Pi. Such an agent runs the code it has just written, and on the Pi that happens beside the family's data and the stack's credentials. It would also take memory and CPU from the services. Development happens in Track A, on a runner that holds nothing of an install.

## What each track may never do

| | Never | Status |
|---|---|---|
| Track A | Reach an install or its credentials; merge, deploy or release; change `.github/`, the agents' instructions or the linters' entry point | Enforced today: no shell and no network tool for the model, a separate job per privilege, and a change refused whole when it touches those paths ([what holds it in](../CLAUDE-AUTOMATION.md#what-holds-it-in)) |
| Track B, diagnostics | Call a write-capable tool; touch the Docker socket, a host shell or application data; send unredacted context | Required of the implementation |
| Track B, maintenance | Run anything the model wrote; take a command, a script or an argument from the model; act on more than one listed identifier | Required of the implementation |

## How each track is stopped

- **Track A**, on its own: delete the `CLAUDE_AUTOMATION` variable, cancel the run, delete the token or disable the workflow ([stopping it](../CLAUDE-AUTOMATION.md#stopping-it)). CI, Dependabot and its auto-merge do not depend on it.
- **Track B**, on its own, and without touching Track A: its model key can be revoked and its notifications muted. Before any maintenance can run, a global emergency stop is required: one switch that makes the engine refuse every operation, whatever the model proposes. Until it exists and has been tested, no maintenance operation is to be enabled.

## Limits on cost and on data sent out

- **Track A, today:** twelve sessions a day for issues and repairs together, 120 turns and 45 minutes at most, on the maintainer's own Claude subscription. It reads the repository, an issue's maintainer-written text and, for a bump, the end of the failed logs, with hidden characters and whatever looks like a credential removed. It sends nothing from an install.
- **Track B, required:** a daily cap on model requests and on the size of each one, on the key of its own, so that a runaway loop stops at a known cost. Context is redacted and minimal, and its contents are listed in the repository. Anything it newly sends off the Pi gets a row in the README's "What leaves your network" table when it is built.

## Consequences

- Two mechanisms to maintain, with no shared code or credential to lean on. A fix to one is not a fix to the other.
- A manual step stands between an incident and its fix: Track B reports, a human decides to open or carry over an issue, a maintainer starts a session, and a maintainer reviews and merges the pull request. The fix is slower than an automatic one, and that delay is the price of the separation.
- A compromise of one track does not give the other's authority: the repository's tokens reach no install, and the GitHub token that Track B needs to open issues must be able to do nothing else: neither change the code nor start a session.
- The Pi keeps its memory and CPU for the services, and holds no tool that writes and runs code.
