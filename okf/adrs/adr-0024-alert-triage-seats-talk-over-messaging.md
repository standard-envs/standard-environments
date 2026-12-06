---
type: adr
title: "ADR-0024: Alert-Triage Seats Run Live and Talk Over Messaging, With No Needs-You Ending"
description: "The alert-triage plugin's roles run as live seats at the same time (a lead that triages, delegates and babysits pull requests; a worker that fixes, pushes and reports) and talk only over logged messaging adapted from cmux's protocol; the one-way executor-prompt file handoff is replaced, the agent never ends by asking the owner, and the seats run on our own harnesses through the SE gateway."
resource: "packages/plugins/alert-triage/src/graph/alert_triage/triage_run.py"
tags:
  - adr
  - alert-triage
  - agents
  - messaging
timestamp: "2026-12-06"
status: stable
related:
  - "okf/architectures/alert-triage.md"
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
  - "okf/adrs/adr-0021-alert-triage-eval-one-multi-step-task.md"
  - "okf/adrs/adr-0025-alert-triage-sandbox-from-the-task-spec.md"
depends_on: []
links:
  - "https://linear.app/standard-environments/document/sta-548-architecture-alert-triage-eval-one-harbor-task-live-seats-over-1fcec38570d1"
  - "https://linear.app/standard-environments/issue/STA-547"
  - "https://linear.app/standard-environments/issue/STA-549"
  - "https://linear.app/standard-environments/issue/STA-546"
---

# ADR-0024: Alert-Triage Seats Run Live and Talk Over Messaging, With No Needs-You Ending

## Status

Accepted. The refactor of the plugin's workflow onto messaging is planned on its own Linear issue
(related to STA-548) before any code changes.

## Date

2026-12-06

## Context

Today triage writes `executor-prompt.md` (`triage_run.py` line 187, the name from `layout.py`) and the
executor reads it after triage has finished: a one-way file handoff, with no way for the worker to ask,
report or be redirected. The fixer's `report_rounds` can end a run as needs-you, and the Slack message
then waits on the owner. The principal's working agent teams instead run a lead and workers live at the
same time over cmux messaging, with every message logged. MAC Bench (STA-546) was studied for its
multi-seat design; its harness was not adopted.

## Decision

1. **Live seats.** The roles run as seats at the same time: a lead that triages, delegates and babysits
   pull requests, and a worker that fixes, pushes and reports back.
2. **Messaging only.** Seats talk only over messaging adapted from cmux's protocol (message, inbox,
   on/off/status, JSON output; states queued, delivered, read, failed), delivered through Claude Code
   hooks (inbox-wait on Stop, StopFailure and SessionStart; inbox-drain on UserPromptSubmit), with
   error handling, backup inboxes and every message logged. The LangGraph triage seat receives through
   middleware that drains its inbox before each model call. A one-way file handoff between roles is a
   defect, in the plugin's main workflow as well as the eval.
3. **No needs-you ending.** The agent never ends by asking the owner. When it is stuck it escalates to
   Opus or decides, and it carries its pull request to ready.
4. **Our own harnesses.** Seats run on our own harnesses with Opus, through the SE model gateway
   (ADR-0003), not on MAC Bench's harness.

## Alternatives considered

- **Keep the prompt-file handoff.** Refused: the worker cannot report back or be redirected, and the
  lead cannot babysit what it cannot hear about.
- **A subagent tool inside one process** (deepagents' `task`). Not chosen: it blocks the parent until the
  subagent ends, so the seats are not live together (STA-549).
- **MAC Bench's harness.** Not adopted; its patterns (seat from a hashed token, one event log, grading
  from world state) are borrowed where they fit.

## Consequences

- `triage_run.py`, `fixer.py`'s `report_rounds`, `plugin_exec.py`'s prompt requirement and the Slack
  needs-you buttons change; the refactor plan lists them in PR-sized steps.
- `evals/goal.md` and the ending labels lose needs-you as an outcome.
- The message log is part of the world state the grader reads (ADR-0023).
