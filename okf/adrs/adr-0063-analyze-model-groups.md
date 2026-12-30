---
type: adr
title: "ADR-0063: Share model group editing between Analyze and Leaderboard"
description: "The selected grouping determines which editor Analyze shows, even when it draws Standard results."
resource: "web/src/components/leaderboard-model-groups.tsx"
tags: [adr, analyze, leaderboard]
status: stable
timestamp: "2026-12-30"
sources:
  - "web/src/components/benchmark-analyze.tsx"
  - "web/src/components/leaderboard-model-groups.tsx"
  - "web/src/components/leaderboard-group-bar.tsx"
related:
  - "okf/architectures/analyze-board.md"
  - "okf/datasets/custom-benchmarks.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1078"
---

# ADR-0063: Share model group editing between Analyze and Leaderboard

[STA-1078](https://linear.app/standard-environments/issue/STA-1078) showed a Standard
group editor when a model setup had no statistics. That editor pools every matching
model. A setup with statistics had no editor in Analyze.

The viewer's selected grouping determines which editor opens. The available statistics
determine which results appear. Metrics and custom SE Analyze pass their existing
summary and rows to Leaderboard's model group controls. This keeps the model picker,
permissions and save behavior consistent without loading another table. A dataset's
SE Analyze workspace continues to list runs.

On custom benchmarks, Leaderboard and Analyze pass both the benchmark ID and
the setup ID when they request a shared reader's stored Model page. Both use
the [same reader grant](adr-0129-reader-page-grants.md#delivery-through-zero).

A Standard group bar also offers `Create model group` (2026-12-22). The bar offers it with
Edit access on a setup that is not archived (only a custom benchmark can be), and not to a
non-admin on a dataset whose Model groups would open on Public or until that is known. One
click switches the grouping and requests a draft. The draft opens only once the setup summary
reads editable, not archived and holding at least one visible task family; otherwise none opens.
The bar reads neither the setup summary nor the editor's choices, so it can offer the button
where no draft opens.

The click resets the setup's cached summary and saved choices, and opening a draft with none open
resets the choices, so the panel decides on reads asked for after the click (STA-1233).
