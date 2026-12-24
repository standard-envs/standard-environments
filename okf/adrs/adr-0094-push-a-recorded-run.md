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
   own routes, under the run and lane names given, with the session ids its CLI's hooks
   would give. The server's counters say how much it holds, so sending again stores nothing
   twice, as long as the session is read the same way each time (4). A seat that is given
   names every session; with none, a traced session keeps the seat tracing saved. A Claude
   Code sub-agent's log is read from beside its lead's: given with it, it is left to it,
   and given without it, the push stops. Without `--lane`, the lane is the one tracing would
   take (STA-1456): the variable, the project file, the settings file of the CLI whose logs are
   sent, else `default`, so the push finds in that lane what tracing saved (4).
2. **Only the end says a run is over.** The push ends the run with a plain end. The
   run-ended event of [ADR-0093](adr-0093-workflow-run-ended-event.md) goes only with
   `--run-ended`, also on a later push. Uploading alone starts nothing.
3. **A sent start dates only the run it makes.** A batch may carry `started_at`. The server
   uses it for the run's start and folder when that batch creates the run. A time without a
   zone is refused; one before 1970 or after the server's clock counts as the server's clock,
   so a wrong clock neither tops the run list nor stops the upload. The CLI takes no time
   from a session it reads as traced where that tracing has off periods: the session's
   earliest one may be private.
4. **Files are sent whole, unless this machine's tracing keeps a state, in that run, of
   that session or of one above it.** A session follows the nearest such state, its own
   first: the way up is the parent each pushed log names (Codex; Claude Code's sub-agents
   are read with their lead). Where it leaves the pushed logs before any state, the session
   goes whole and the command names it. The server's count was made from a reading that left
   steps out, so the
   push reads the session as tracing did: with that project's off periods, a parent before
   its sub-agents, and with what the hooks saved of which turns were private. It reads from
   the log's start, except after a repaired tracing history, where only tracing's saved
   place says what was counted. A damaged history stops the push. Where the history has
   off periods, a sub-agent goes only when the session that started it was sent in the
   same push, since that one's turns bound it. Otherwise it is held back, named and not
   counted, and if nothing else was sent the push ends with that as its error. So is a
   session this machine's tracing recorded as split over more than one run by
   `se workflow done` (STA-1140), and what it started, when the push names one of those
   runs: it would store another run's part there again. A session with no step to send is
   named too and never posted, so a wrong or empty file makes no run. The periods
   are the ones tracing counts (STA-1272): the project's switches and that CLI's
   `standardenvs.json`, where a change discards what came before it and `enabled: false`
   stops everything. A session sent whole is bounded by neither, since the file's switch is
   for what hooks send. A fork's copy of its parent's turns (STA-1503) goes as tracing left it:
   out where tracing skipped it, in where tracing had sent it, since the server counts steps.
   A fork sent whole keeps the copy.
5. **The connection is `done`'s.** The workflow, address and key come from where
   `se workflow done` takes them, so a CLI default with no project file works, and `--cli`
   picks where CLIs' connections differ. A log's path still says whose it is where a CLI's
   own layout names it: `--cli` names only the others.

## Alternatives considered

- **A second upload route for whole runs.** Two deposits would have to be kept the same.
- **Start refinement from the upload.** A run half pushed would be refined.
- **Send a sub-agent without its parent's log unbounded, or bounded by nothing.** Either
  sends steps on a guess about when the parent was private.
- **Always send the event.** A run pushed for reading would start a round nobody asked for.
- **Stop when the server holds steps this push did not send.** A run live tracing began
  could then not be completed.
- **Keep each session's last step time on the server and compare.** It would also cover a
  session traced on another machine, for a column, a migration and a receipt field.

## Consequences

- A CLI with this command and an older API: the API refuses a batch that carries `started_at`.
- A run name the lane already has takes the sessions in. The command says so.
- Another machine's tracing is not known here. A session traced there with tracing off, and
  pushed from here into the same run, can lose steps and store others twice; under another
  run name it arrives whole.
- What a log never held stays missing: Antigravity's files do not link its conversations,
  so one that no hook read goes whole, and Grok's hold no tool output and no times.
