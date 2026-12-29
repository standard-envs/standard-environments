---
type: adr
title: "ADR-0089: Compact task values are stored beside an Analyze board's cells"
description: "Each run group's cell means and counts are stored once more in one compact part, and the board-wide part holds the few figures the first view reads from cells, so a page can open without them."
resource: "services/api/src/ge_api/services/analyze_parts.py"
tags:
  - adr
  - analyze
  - zero
  - performance
status: stable
timestamp: "2026-12-22"
sources:
  - "services/api/src/ge_api/services/analyze_parts.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/services/analyze_team.py"
  - "services/api/tests/test_analyze_board_text.py"
  - "services/api/tests/test_analyze_team_parts.py"
  - "services/zero/src/queries.ts"
  - "web/src/data/board-parts.ts"
  - "web/src/lib/zero-reads.tsx"
  - "web/src/components/analyze-board/board-model.ts"
  - "web/src/components/analyze-board/board-sector-charts.ts"
related:
  - "okf/adrs/adr-0061-public-analyze-boards.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1392"
  - "https://linear.app/standard-environments/issue/STA-1506"
---

# ADR-0089: Compact task values are stored beside an Analyze board's cells

## Status

Accepted on 2026-12-22 for [STA-1392](https://linear.app/standard-environments/issue/STA-1392),
in three changes. The first stores the new parts, the second adds the Zero queries that
read them, and the third has the page open from them. Amended on 2026-12-23 for
[STA-1506](https://linear.app/standard-environments/issue/STA-1506): decision 8 names one more
card that asks, and decision 9 is new. Amended on 2026-12-29 for
[STA-1840](https://linear.app/standard-environments/issue/STA-1840): decision 10 adds
`first_view.team_later` for lazy team document parts without altering
`VIEW_PARTS` or `first_view.later`.

## Context

A page that opens an Analyze board receives every part of its document. On RandomBench's
board that is 6,172 parts and 34.5 MB decoded, of which 5,792 parts and 31.1 MB are cells, one
part per run group and task. The first view needs two small things from the cells: each
measure's range, and the task counts the frontier cards print for a group they leave out. The
two By task cards, which sit further down, and the tasks under Worth analyzing, in a closed
fold, read no more of a cell than its mean and count.

A local test on 2026-12-22 gave a client the same board both ways, through zero-cache 1.12.0
with this repo's settings (12 pairs of reads, medians). Reading every part took 1,907 ms to
complete and index. Reading only the parts the first view needs took 242 ms, for 2.3 MB
decoded. The board was synthetic, the client was Node, and the test read
`analyzeBoards.parts`. The second change repeats the test for a published benchmark's shared
answer, `analyzeBoards.publicSelection`; its pull request holds the figures.

## Decision

1. **One values part per run group.** `["task_values", <config>]` holds the group's tasks and,
   per measure, each task's mean and count at that task's place, null where there is no cell.
2. **The board-wide part holds the rest under `first_view`:** each measure's cell count and
   range (`cell_range`), each group's reward tasks and how many of them have each frontier
   measure (`frontier_tasks`), each values part's digest (`task_values`), and one digest over
   every part loaded after the first view (`later`).
3. **The cells stay.** The REST board, the judge pairing and the public listing read them.
4. **The new content is no part of the document.** Every document read leaves it out, so the
   REST board does not change. The Zero queries that return the whole board leave out the
   values parts, so an open tab receives the parts it received before; `first_view` arrives
   inside the board-wide part, and a page from before the third change drops it.
5. **The later parts are drawn only when their digest is the one `first_view` names.** The page
   reads the two through separate queries, and the digest keeps it from drawing the values of
   one build beside the board of another. The page checks `later`, not each values part's own
   digest: a commit can move a field median or a tool name and no values part. It hashes the
   `task_values`, `task_field` and `tool_names` parts it received exactly as Python wrote
   them, so a part it does not know changes nothing. For boards with `first_view.team_later`
   ([ADR-0111](adr-0111-team-agent-analytics.md)), the same delivery must also match the digest
   over its team and step parts. A mismatch follows the existing wait and REST fallback.
6. **Boards stored before this are rebuilt once,** by the start-up pass that does so for
   every such key (`BOARD_SECTIONS`).
7. **Each Zero query that returns a board's parts gains two that split it.**
   `analyzeBoards.view` and `analyzeBoards.values` open by the key row `parts` opens by;
   `analyzeBoards.publicView` and `analyzeBoards.publicValues` open by the grant row
   `publicSelection` opens by. So there is no new permission rule: losing the last key a
   viewer holds on a board, or a withdrawn grant, closes the split queries in the commit that
   closes the whole one.
   The view queries name three parts: `["board"]`, `["tasks"]` and `["stale"]`. The values
   queries exclude instead: every other part but the cells and the page evidence, so a section
   stored later reaches a page without a change to Zero. `publicView` carries the judge
   pairing whole, as `publicSelection` does.
8. **The page asks for the later parts when a card that needs them comes within 1,300 px of
   the screen.** Those are the two By task cards, Tools called and the tasks under Where to look;
   until then each shows one loading line. Since STA-1506 both By task cards are in a closed fold,
   which asks once opened. A ranking card on a board with sectors asks too, when the build stores
   no sector cells of its measure: its bars are drawn, and the line stands where its sector chips
   go. The distance is in pixels, not screen heights, so a
   taller window asks no further ahead. A page that has drawn a board's values asks for the
   next build's at once, and keeps the old board on screen until they match. Later parts that
   are missing or do not match for 3 seconds send the page to the REST board, reported as a
   fallback with the reason `mismatch` when the digest was the cause.
   The first view stays on the page when the live copy stops. Status names the canonical digest
   of the board's delivered parts (`parts_digest`: `v1:` over `["board"]`, `["tasks"]` and judge
   `["board"]` for first-view boards, `w1:` SHA-256 over all document parts for legacy whole
   boards); when delivered parts do not match `parts_digest` and are not ahead of an earlier
   matched status, the page reads that build from REST with reason `mismatch` until they match
   (STA-1544, 2026-12-26).
9. **The page works out a sector's figure the build does not store (STA-1506).** Time and speed
   and Behaviour rank run groups on 21 measures with no stored sector cells. Each term's
   `task_keys` are in the first view and each task's mean is in the values parts, so
   `foldedAxis` takes the mean or median the registry's `config_aggregate` names. It works out a
   term only where the values cover what the stored counts say, so a value kept from a reader
   leaves no figure rather than a wrong one. A measure whose stored cells hold their aggregate,
   and every figure over the whole board, is read as stored. A test on each side holds the two
   workings to one file, `sector-folds.json`.
10. **Team lazy parts carry their own digest, `first_view.team_later` (STA-1840).**
    `TEAM_APART` stores `["team_seats"]`, `["team_seat_tasks"]`, `["team_roles"]` and
    `["workflow_steps"]` once per board. It leaves no placeholders in `["board"]`, so readers
    from an earlier release can assemble the sections in any order. The existing `analyzeBoards.values`,
    `publicValues` and `grantValues` queries deliver the parts. REST assembles them into the document.
    Their names and digests hash into `first_view.team_later`, omitted when a board has none.
    A role change therefore moves the board digest while preserving the `v1:` part list
    and the definition of `first_view.later`.

No migration and no publication change: the parts table takes any part name, and its
published columns are the same.

## Old and new releases together

| Situation | What happens |
| -- | -- |
| A release goes forward | Zero is released before the workers, so it hides the values parts before one is written |
| A worker from before this rebuilds a board | It deletes the values parts with every other part its document lacks, and writes the board-wide part without `first_view` |
| Zero is rolled back while the parts are stored | An open tab receives the values parts too, and leaves them out of the board it reads whole |
| The page opens a board without `first_view` | It reads every part, as it did before the third change |

## Alternatives considered

- **Send today's cells later instead.** Reaching a By task card would load about 34.7 MB,
  against about 6.2 MB with values parts.
- **One values part per measure.** One changed trial would rewrite every one of them, about
  2.56 MB more, where one group's part is about 160 KB.
- **Store the other 21 measures' sector cells in the first view (STA-1506).** On a synthetic board of
  RandomBench's size with every measure on every task, the board-wide part grows by 1,520,645 bytes of
  JSON (299,187 with gzip), for figures most readers never pick. Boards already stored would need
  a rebuild.
- **Store them as one more later part (STA-1506).** 233,017 bytes packed (97,394 with gzip), beside values
  parts that already hold what they are made of, and the same rebuild.
- **Publish `analyze_board_cells` by row.** About 191,000 more replicated rows on a board of
  this size, and a publication change.

## Consequences

- A changed cell writes one more part than before. A whole build of RandomBench's board
  stores about 2.6 MB more.
- Splitting takes longer, on the worker's event loop. On a synthetic board of that size, the
  values parts added 185 ms to a 544 ms split and hash.
- A reader receives the later parts only on nearing them. In Chromium on a local stack at
  50 Mbps with 20 ms added each way, on a synthetic board of that size (2026-12-23, medians of
  6 loads of each page), the first cards showed after 1,288 ms against 2,788 ms, with 3.0 MB
  received against 35.8 MB. The later parts add 5.7 MB. Scrolling straight to By task, on a
  page that asked one screen height ahead, showed its loading line for 116 ms, and not at all
  with no limit on the link. On a page that asked 400 px ahead it showed for 517 ms (4 loads).
- On the released page (2026-12-23, RandomBench's Model groups board, a 720 px window, 3 loads
  each), scrolling at about 1,000 px/s showed By task's loading line for a median of 768 ms when
  the page asked one screen height ahead (658 px) and for 0 ms at twice that. The values took
  1.0 to 1.5 s from one screen away to drawn (6 loads at a slower scroll), so a faster scroll, or a
  sector link that jumps to the card, can still show the line. A reader who stops up to 1,300 px
  short of a card loads the later parts without seeing it.
- Working out a sector's figures (STA-1506) adds no byte to any part and rebuilds no board. In Node, on
  that synthetic board, one measure over one axis took a median of 0.53 ms and at most 9.10 ms (840 runs).
  All 9,408 worked-out cells had the build's own counts, and values within 8.7e-16 of its own, relatively.
- The one-time rebuild withdraws each public board's shared answer until the worker grants it
  again, as every rebuild that changes a part does
  ([ADR-0061](adr-0061-public-analyze-boards.md)). The last key added to every board marked
  32 boards (production logs, 2026-12-22).
