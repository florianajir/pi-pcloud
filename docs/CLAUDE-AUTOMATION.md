# Claude on GitHub

For the maintainers of this repository: an install of the stack neither runs nor needs any of this.

Claude Code works on the repository in two cases, on GitHub's own runners, and always ends with a pull request that a maintainer reviews:

- **An issue**, when a maintainer starts the workflow on it.
- **A dependency bump whose CI failed**, once per pull request of Dependabot's, on its own.

It never merges, deploys or releases, and it reaches nothing outside GitHub: no credential of a running install exists there, and nothing runs on the Pi. It is off until [set up](#setting-it-up). It is one of two tracks that share nothing with a running install, as [the decision record](adr/0001-separate-repository-automation-from-production-operations.md) explains.

## Using it

**On an issue.** Run it from *Actions → Claude → Run workflow*, or:

```bash
gh workflow run claude.yml -f issue=123
gh workflow run claude.yml -f issue=123 -f paths="config/ntfy scripts/ntfy-*.sh docs"   # and nothing else
```

Claude reads what the maintainers wrote on the issue, and nothing of what others did: anybody can write on a public repository. On someone else's issue, state the task in a comment first.

**On a failed bump.** Nothing to do. For one that failed before the repairs were on, start its CI again: `gh run rerun <run-id> --failed`. Claude gets the bump, its description, the end of the failed jobs' logs, those of the containers that failed, and the source of both versions, when the image's labels name its repository. It settles the cause there, and changes nothing only when a repair is out of its reach. It opens a pull request of its own, which holds the bump and the repair; Dependabot closes its own once that one is merged. A second session, which did not write the repair and only reads, first approves it or not. Its verdict is in the description, and a repair it does not approve is a draft. Claude never pushes to Dependabot's branch, where [auto-merge](../CONTRIBUTING.md) would take the repair in without a review.

**Then.** A comment on the issue or the bump tells when a session started and how it ended: a pull request, a diagnosis without a change, or a failure and its reason, each with a link to the run. In the pull request:

1. Read the change as you would a stranger's. Its text may have been steered by an issue, a log or a release note.
2. Select **Approve workflows to run**: GitHub holds the CI of what a workflow opened until a maintainer does. The description already gives the result of `make lint` and `make test`; a draft means that one of them did not pass, or that the second session did not approve the repair.
3. Merge it yourself.

To try a bump again, delete that comment from its pull request, then start its failed CI run again: a session starts if it fails once more. Starting a run of this workflow again does nothing, whoever does it.

## What holds it in

The model's instructions ask it to behave. These do not depend on them:

| Job | Claude token | GitHub token | Runs |
|-----|--------------|--------------|------|
| `guard` | No | Reads the repository, its runs and deployments; writes comments | `automation.py`, from `main` |
| `agent` | **Yes** | Reads the repository | Claude, with file tools alone |
| `verify` | No | Reads the repository | `make lint` and `make test` on the change |
| `review` | **Yes** | Reads the repository | Claude, which can only read files, on a repair that passed |
| `publish` | No | Pushes a branch, opens the pull request | `automation.py`, from `main` |

- **Who starts it.** The account's numeric ID must be in `MAINTAINERS`, in [`automation.py`](../.github/claude/automation.py), and still have write access. Starting a workflow takes a token with the `actions` permission: one that can only write issues, such as a monitoring tool's, cannot start a session, whatever it writes or labels.
- **Which bumps.** The run must be CI's, started by Dependabot and, if it was started again, by a maintainer; for an open pull request of its own, from this repository, to `main`. Every commit must be Dependabot's, signed by GitHub, and change only the files that hold versions. Anything else, a fork's pull request first, is refused.
- **One attempt.** The comment is written before the session starts, and a bump that has one gets no other, rebased or not: a new failure adds a line to it. Claude's own pull requests are not Dependabot's, so they start nothing.
- **What Claude can do.** Read and edit files in the checkout. It has no shell, no network tool and no MCP server, so neither the token nor a file outside the checkout is within its reach. Upstream's source is fetched before it starts, from GitHub or Codeberg only, and nothing of it runs; its links and its instructions to agents are left out. Hidden characters, HTML comments and whatever looks like a credential are removed from what it reads.
- **What gets out.** A change is refused whole if it touches `.github/`, `CODEOWNERS`, the agents' instructions, the linters' entry point or a script that a workflow runs with a token that can write; if it holds the Claude token, a binary file or a link; or if it exceeds 40 files or 3000 lines. A repair is also refused if it changes a version, a test or the linters' settings, or exceeds 8 files or 300 lines. GitHub itself refuses a push that changes a workflow with this token.
- **The second session's approval.** It is an opinion in the description, not a GitHub approval, which GitHub refuses from the account that opened the pull request. It sees the change, the failure and upstream's source, not the first session's explanations. Nothing merges on it.
- **How much.** None starts once six ran in the last 24 hours, both cases together; a repair takes two. The first may last 120 turns and 45 minutes, the review 80 and 30. They run Claude Opus 5.6 at high effort, set in `claude.yml`.

What remains is the change itself: wrong, or harmful in a way that passes the tests. The review is what stops it.

## Setting it up

Four settings, which only an administrator of the repository can change. Until the last one, the workflow does nothing.

1. **The environment that holds the token**, which only `main` may enter:

   ```bash
   gh api -X PUT repos/{owner}/{repo}/environments/claude --input - \
     <<< '{"deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}'
   gh api -X POST repos/{owner}/{repo}/environments/claude/deployment-branch-policies -f name=main
   ```

2. **The token.** `claude setup-token` prints one for your Claude subscription, whose limits the sessions then share with you. It is valid for a year. Store it in the environment, not in the repository's secrets, which any branch's workflow could read:

   ```bash
   gh secret set CLAUDE_CODE_OAUTH_TOKEN --env claude
   ```

3. **The right to open pull requests**, *Settings → Actions → General → Allow GitHub Actions to create and approve pull requests*:

   ```bash
   gh api -X PUT repos/{owner}/{repo}/actions/permissions/workflow \
     -f default_workflow_permissions=read -F can_approve_pull_request_reviews=true
   ```

   It lets a workflow approve one too. Should `main` come to require an approval, a workflow with `pull-requests: write` could give it.

4. **The switch.** Start with the issues, which only run when asked, and a small one:

   ```bash
   gh variable set CLAUDE_AUTOMATION --body issues   # then: all; or repairs alone
   ```

## Stopping it

```bash
gh variable delete CLAUDE_AUTOMATION   # no session starts any more
gh run cancel <run-id>                 # a session in progress publishes nothing
gh secret delete CLAUDE_CODE_OAUTH_TOKEN --env claude
```

`gh workflow disable claude.yml` stops it as well. CI, Dependabot and its auto-merge do not depend on it. If the token may have leaked, also revoke it in your Claude account's settings.

## Keeping it up

- **The action.** `anthropics/claude-code-action` is pinned to the commit of a release, and installs the Claude Code version that release names. Dependabot proposes the next ones, which do not merge on their own: read [what changed in it](https://github.com/anthropics/claude-code-action/releases) first.
- **The rules.** They live in `.github/claude/`, which no session can change. `tests/claude-automation-test.py`, part of `make test`, checks each refusal and what the workflow grants to each job.
- **Debug logging.** Do not turn on step debug logging (`ACTIONS_STEP_DEBUG`) for this workflow: the action would then print the whole session in a public log.
