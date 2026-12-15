---
type: adr
title: "ADR-0052: Keep Analyze card choices while the same board comes back"
description: "The Analyze page keeps each card's display choices in memory for one viewer, access, comparison and drawn board, so a board that unmounts and returns reopens them; searches and picked tasks are never kept and clear when the drawn names change."
resource: "web/src/components/analyze-board/card-choices.tsx"
tags: [adr, analyze, leaderboard, zero]
status: stable
timestamp: "2026-12-15"
sources:
  - "web/src/components/analyze-board/card-choices.tsx"
  - "web/src/components/analyze-board/analyze-board.tsx"
  - "web/src/components/benchmark-analyze.tsx"
  - "web/src/lib/zero-leaderboard-page.ts"
related:
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/adrs/adr-0049-leaderboard-first-read.md"
links:
  - "https://linear.app/standard-environments/issue/STA-977"
---

# ADR-0052: Keep Analyze card choices while the same board comes back

[STA-977](https://linear.app/standard-environments/issue/STA-977): a definition mark drops the
shown leaderboard page's Zero key, `useOwnedZeroLeaderboardPage` reports the row gone, and
Metrics unmounts `AnalyzeBoard` until REST answers. Every card's `useState` went with it, so
the same group's board came back on its defaults.

## Decision

`BenchmarkAnalyze` stays mounted and holds the cards' display choices in memory (`CardChoices`):
Chart or Table, All or Lineup, the measure, a table's order and a Show all the viewer pressed, and
Tools called's kind. A card reads them as it mounts and writes on each change, so the parent does
not re-render per keystroke.

Searches and By task's picked task are not kept (`useCardInput`). REST names a task the viewer
may no longer see "hidden task N" under the same `board_id`, and nothing the page reads says the
aliases are unchanged, so a kept search or task could sit beside a hidden task's alias. A mounted
card also clears them in the first render that draws another scope or board, or task keys, names
or tool kinds and names that differ from the last document it drew; a pending read changes
nothing. That comparison uses the document already drawn and ends with the mount.

The values belong to one scope (viewer, role, Zero permission-list generation and revocation
time, source, workspace, Standard group and requested partition or model setup and audience)
and one drawn document (board key with its effective partition, and that document's
`board_id`). Any other scope or board, or a 401, 403 or 404 on the drawn board's reads (summary,
page and group read for a Standard board; model summary and model rows for a model setup) or the
board's own, drops them, and a mounted card looks them up again in the first render on another
scope or board. Other failures keep them.

Nothing goes to storage, no read or timer is added, and the board's rows and documents are
not kept. The pass line, lineup, detailed statistics and sector, coverage, pass and
reference-judge pickers keep their own state.

## Consequences

A return after another board, scope or refusal opens on defaults, even when the first viewer,
group or board comes back, and so does a board replaced in place. A search or picked task never
survives a return, and clears in place when the drawn names change. A kept choice the returned
board no longer offers falls back as a new one does. Leaving Metrics or the page drops
everything.
