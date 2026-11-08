# general-environments

See [CLAUDE.md](CLAUDE.md) for the shared repository rules and its Codex workflow
for Astra orchestration, Sol/Luna routing, review, verification and PR monitoring.
The Agents rule for Claude Code delegation applies only to Claude Code sessions.
Polling policy and its permitted recovery reconcile are defined by Code rule 10 in [CLAUDE.md](CLAUDE.md).
Keep opened PRs out of draft (`isDraft: false`) so the quality gate and `Code review` workflow run on every push, and when babysitting a PR, validate every review finding against the codebase, reply inline on each thread with the fix commit SHA or evidence, and resolve the thread.
