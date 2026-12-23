---
type: adr
title: "ADR-0094: A run recorded elsewhere is pushed through the live deposit"
description: "se workflow push sends a finished run's saved logs as live batches under the run's names, then ends the run; the run-ended event goes only when asked."
resource: "cli/src/ge_cli/_workflow_push.py"
tags:
  - adr
  - cli
  - traces
  - workflows
status: stable
timestamp: "2026-12-23"
sources:
  - "cli/src/ge_cli/_workflow_push.py"
  - "services/api/src/ge_api/services/trace_ingest.py"
related:
  - "okf/adrs/adr-0079-live-agent-tracing.md"
  - "okf/adrs/adr-0093-workflow-run-ended-event.md"
  - "okf/architectures/trace-data.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1382"
---

# ADR-0094: A run recorded elsewhere is pushed through the live deposit

## Status

Accepted on 2026-12-23 for
[STA-1382](https://linear.app/standard-environments/issue/STA-1382).

## Context

A run that was recorded without tracing, on another machine or another day, is as useful to
a workflow as one traced live. `se traces push` uploads files as a loose group, which is no
run of a workflow and starts nothing.

## Decision

1. **One deposit.** `se workflow push` sends each session as live batches to the workflow's
   own routes, under the run, lane and seat names given, with the session ids its CLI's hooks
   would give. The server's counters say what it holds, so sending again stores nothing twice.
2. **Only the end says a run is over.** The push ends the run with a plain end. The
   run-ended event of [ADR-0093](adr-0093-workflow-run-ended-event.md) goes only with
   `--run-ended`, also on a later push. Uploading alone starts nothing.
3. **A sent start dates only the run it makes.** A batch may carry `started_at`. The server
   uses it for the run's start and folder when that batch creates the run. A time without a
   zone is refused; one before 1970 or after the server's clock counts as the server's clock,
   so a wrong clock neither tops the run list nor stops the upload.
4. **Files named are sent whole.** No tracing-off period applies to them.

## Alternatives considered

- **A second upload route for whole runs.** Two deposits would have to be kept the same.
- **Start refinement from the upload.** A run half pushed would be refined.
- **Always send the event.** A run pushed for reading would start a round nobody asked for.

## Consequences

- A CLI with this command and an older API: the API refuses a batch that carries `started_at`.
- A run name the lane already has takes the sessions in. The command says so.
- What a log never held stays missing: Antigravity's files do not link its conversations,
  and Grok's hold no tool output and no times.
