---
type: adr
title: "ADR-0022: The Alert-Triage Eval's Apps Are MCP Servers We Write"
description: "Every app the alert-triage agent touches in its eval is an MCP server of our own: read-only apps replay recordings of the real service, apps the agent writes to keep state in SQLite seeded from those recordings, and GitHub is a replica made of our MCP server plus a git remote holding the repository as it was at the case's commit."
resource: "packages/plugins/alert-triage/evals/apps/README.md"
tags:
  - adr
  - alert-triage
  - evals
  - mcp
related:
  - "okf/architectures/alert-triage.md"
  - "okf/adrs/adr-0021-alert-triage-eval-one-multi-step-task.md"
  - "okf/adrs/adr-0023-alert-triage-eval-graded-from-world-state.md"
timestamp: "2026-12-06"
status: stable
depends_on: []
links:
  - "https://linear.app/standard-environments/document/alert-triage-eval-decisions-and-plan-2026-12-06-supersedes-the-rebuild-b2a54cad8a1c"
  - "https://linear.app/standard-environments/document/sta-548-architecture-alert-triage-eval-one-harbor-task-live-seats-over-1fcec38570d1"
  - "https://linear.app/standard-environments/issue/STA-525"
  - "https://linear.app/standard-environments/issue/STA-534"
---

# ADR-0022: The Alert-Triage Eval's Apps Are MCP Servers We Write

## Status

Accepted.

## Date

2026-12-06

## Context

The alert-triage plugin talks to Gmail, Slack, GitHub (REST, GraphQL through `gh`, `git push`),
Cloud Logging, Cloud Monitoring, Error Reporting, Secret Manager, Aikido and OSV. The eval cannot use
the real services: a case is a moment in the past, and the agent's writes must land somewhere the
grader can read. The fakes kept in `evals/apps/` are HTTP fakes of the real hosts, and no agent has
run against them. Xiaomi's MiMo RL environments serve each app as an MCP server over a SQLite state
file, and the MCP server catalogue has servers for most of these apps.

## Decision

1. **Each app is an MCP server we write**, on our own app-server template (STA-525).
2. **Read-only apps replay recordings.** Where the agent only reads (Logging, Monitoring, Error
   Reporting, Aikido, OSV), the server answers from scrubbed recordings of the real service's answers
   for that case, matched on the request.
3. **Apps the agent writes to keep state in SQLite.** Gmail labels, Slack messages, pull requests,
   review threads, checks and pushes live in a SQLite file per app, seeded from the case's recordings.
   The grader reads that state (ADR-0023).
4. **Borrow, never drop in.** Catalogue MCP servers, MiMo apps and the kept HTTP fakes lend code, tool
   names, schemas and state shapes, adapted onto our template. None is run as-is with its own setup,
   and none lends data: the data is our own recorded cases.
5. **GitHub is a replica.** Our GitHub MCP server mocks GitHub over SQLite (pull requests, review
   threads, checks, bot comments). Behind it is a git remote holding the real repository as it was at
   the case's commit, so the plugin's `git fetch` and `git push` work unchanged. How that snapshot is
   stored (for example one bare repository per case) is a storage detail, not a further decision.

## Alternatives considered

- **The real services, with a test account.** Refused: a past case cannot be replayed on a live
  service, and live writes would reach real people.
- **A catalogue MCP server as-is.** Refused: each brings its own setup and data, and none records what
  the grader needs.
- **The kept HTTP fakes as the eval's apps.** Not chosen: the agent reaches its tools over MCP in the
  eval; the fakes' contracts and vendor behavior are borrowed instead.

## Consequences

- Every outbound call the plugin makes needs a server and tool that answers it; STA-553 lists the calls
  and which are still unserved. Since 2026-12-08 that includes `list_repository_security_advisories`,
  which triage calls on the GitHub server for a package's own advisories (STA-581).
- The plugin must be pointed at these servers instead of the real hosts (an open decision on STA-553).
- Recording each case is its own step (STA-531), and a value missing from a real answer is never made up.
