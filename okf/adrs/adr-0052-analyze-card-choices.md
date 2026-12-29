---
type: adr
title: "ADR-0052: Keep Analyze card choices while the same board comes back"
description: "The Analyze page keeps each card's display choices in memory for one viewer, access, comparison and drawn board, so a board that unmounts and returns reopens them, and a kept measure or order the card stops offering comes back once offered again. Searches and picked tasks are never kept. They clear in place once any task or tool name they search or pick from is gone, even one they do not match, as when an added duplicate name changes an existing task's label, or a task row is lost with its labels unchanged."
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
Tools called's kind. Agreement with a reference judge keeps neither its reference judge nor its
ROC-AUC, Precision or Recall measure: a rerender keeps a pick the board still offers, and each
mount opens on the first reference judge offered and ROC-AUC. A card reads the kept choices as it
mounts and writes on each change, so the parent does not re-render per keystroke. While the card
does not offer a kept measure, as when a same-board refresh drops it for a while, it shows the
first listed one; a task table does the same for a kept order its measure does not offer. That
fallback alone writes nothing, so the choice shows again once the same card, scope and board offer
it. Pressing a measure, the shown one included, replaces the kept measure, and pressing an order
replaces only the kept order.

Searches and By task's picked task are not kept (`useCardInput`). REST names a task the viewer
may no longer see "hidden task N" under the same `board_id`, and nothing the page reads says the
aliases are unchanged, so a kept search or task could sit beside a hidden task's alias. A mounted
card also clears one in the first render on another scope or board, or once any name it searches
or picks from is gone, even one its value does not match. By task's search and pick and the task
tables' searches compare each task's key, full and short name as one tuple, and each stored task
row by its key alone (`taskNames`), so a task whose row is gone clears them even when its names
read the same, as twins named by their keys do. A row that comes back is an addition. Adding a
task keeps the search and pick if the full and short labels of the existing tasks stay the same.
A duplicate name can change an existing label, which clears them. Tools called's search compares
the names of the kind it shows. Reordered rows, a name repeated under another configuration,
value-only changes and changes the input cannot name keep it. Each input holds the last names it
saw only while it is mounted.

The values belong to one scope (viewer, role, Zero permission-list generation and revocation
time, source, workspace, Standard group and requested partition or model setup and audience)
and one drawn document (board key with its effective partition, and that document's
`board_id`). Any other scope or board, a 401, 403 or 404 on the drawn board's reads (summary,
page and group read for a Standard board; model summary and model rows for a model setup) or the
board's own, or a model setup's rows read settling on 409 because its saved tasks are unavailable,
drops them, and a mounted card looks them up again in the first render on another scope or board.
Other failures keep them; a Standard page answers unavailable saved tasks with 404, which already
drops them. A store over a group's or setup's row keeps its `board_id`, but a dataset group or
model setup whose page is gone loses its row (`analyze_stats.py`), and the row built later has a
new `board_id`, so its choices reset.

Nothing goes to storage, no read or timer is added, and the board's rows and documents are
not kept. Other controls keep their existing homes: the lineup in the address and the
remembered selection, its collapse in browser storage, and the pass line, detailed statistics and
the sector, coverage, pass and reference-judge pickers in component state, which opens on its
defaults when it mounts again (`analyze-board.md` lists each). Team and step views keep their
measure group in the same store, separately for role appearances and for each member
configuration, seat and step. The workflow panel itself belongs to the drawn board and access scope.

## Consequences

A return after another board, scope or refusal opens on defaults, even when the first viewer,
group or board comes back, and so does a board replaced in place. The account's permission-list
generation is part of the scope, so a permission change resets mounted cards while the board stays
open. A search or picked task never survives a return, and By task's chart then opens on its first
listed task. In place, one clears once any name it searches or picks from is gone, even one it
does not match, so a still-valid search or pick can clear. That includes an existing label an added
duplicate name changes, and a task row lost while its labels stay the same. An addition that leaves
the full and short labels of the existing tasks as they were keeps it. A kept measure or order the
card does not offer shows the first listed one until the card offers it again, then shows again
unless the viewer pressed a button of its kind meanwhile. Leaving Metrics or the page drops
everything.
