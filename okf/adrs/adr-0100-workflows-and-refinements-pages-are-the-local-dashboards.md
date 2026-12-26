---
type: adr
title: "ADR-0100: The app's Workflows and Refinements pages are the local dashboard's"
description: "The app's two screens are its own pages, built with the local refinement dashboard's page as the spec, while the logic stays the dashboard's own code, reached through the service's records."
tags: [adr, workflows, refinement, web]
timestamp: "2026-12-25"
status: stable
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0079-live-agent-tracing.md"
  - "okf/architectures/trace-data.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1610"
---

# ADR-0100: The app's Workflows and Refinements pages are the local dashboard's

## Status

Accepted on 2026-12-25 for [STA-1610](https://linear.app/standard-environments/issue/STA-1610).
It changes decision 8 of [ADR-0086](adr-0086-refinement-service.md). Built so far: the read of
a workflow's lanes (STA-1611,
[trace data](../architectures/trace-data.md#live-workflow-runs-sta-1139)), and in decision 7 the
section's new name and the admins' move to Settings (STA-1615,
[ADR-0099](adr-0099-refinement-sessions-kept-for-the-admins.md) decision 4). The rest of the
pages described here is not built.

## Context

Refinement was built, and is used, with a local dashboard, called dev here. The app's own
workflow and refinement pages differ from it: a workflow has no level for a lane's runs, and
some settings are missing or behave differently. STA-1610 asks that the two screens,
Workflows and Refinements, match dev one to one in logic and behavior.

## Decision

1. **The app's pages, dev's logic.** The pages are the app's own, built to dev's page as the
   spec, and the logic is dev's own code, through the service's records.
2. **Ported one by one.** The app's pages match what dev's page does, function by function:
   the same order, words, states and behavior, in the app's colors and controls. The
   decisions and sentences dev's Python makes come through the service's records, and none of
   that logic gets a second copy in TypeScript, so a change to it reaches the app with the
   service's next version.
3. **Dev wins.** Where an earlier design or ticket decided differently from dev, dev's way is
   taken. Every setting is mapped, and one that cannot be the same when hosted gets the nearest
   thing, which the user is told.
4. **Four levels.** Workflows shows the list of workflows, a workflow's lanes, a lane's runs
   by time, and one run's sessions and traces. The fourth level is the app's own live page,
   which dev does not have, and only its way back to the levels above changes. Settings are a
   card on levels 2 and 3. The fourth level loads only when somebody opens a run, and levels 1
   to 3 read a running run again only at its start and end
   ([STA-1610](https://linear.app/standard-environments/issue/STA-1610)).
5. **Before the service is on, and without one.** The levels show real runs from the app's own
   rows, with refinement's controls off. The settings card shows every setting with dev's
   defaults, open, as dev opens it while no target is set. Its lists open and show each choice,
   but nothing can be picked, typed or saved, and one line says why. The default brief is the
   engine's own text and this repository is public, so its box only says `Default`. The service
   sends the text to the signed-in owner once it is on.
6. **Runs and End run.** Levels 2 and 3 count and list the app's own rows, running and ended
   alike. The End run button sends the run-ended event, so a run of a lane that is on is
   refined however it ended, and a run of a lane that is off is not.
7. **Refinements.** The Refinement sessions section is renamed to Refinements for everyone
   and shows dev's cards. The admins' switch for collecting sessions, and what it collects,
   move to Settings, Plugins, on the Workflow refinement card, for admins only.
8. **Where hosted differs.**

   | In dev | In the app |
   | -- | -- |
   | a folder path as the target | a linked repository and folder, for a lane too |
   | a database variable | the workflow's Database form |
   | the CLI proxy switch | no switch: a line that names what the reader picked in Settings, Plugins (Workflow refinement), with the way there |
   | files on the disk | the round's own files, kept in the bucket |

## Alternatives

- **Serve dev's own files.** Nothing can serve them until the service is switched on, they
  know nothing of runs still going or of the fourth level, and they ask again on a timer,
  which the app may not do.

## Consequences

- A copy of the app with no service address is to show the Workflows levels, where ADR-0086
  had it show nothing of refinement.
- The service has to pass on, in its records, what dev's pages show.
- Each of these changes with the pull request that builds its part:
  - [ADR-0088](adr-0088-workflow-repository-link.md): one link per workflow (its decision 1;
    decision 8 here), and nothing about repositories without the service (its decision 5;
    decision 5 here).
  - [ADR-0093](adr-0093-workflow-run-ended-event.md): End run stays a plain end (its
    decision 1; decision 6 here).
