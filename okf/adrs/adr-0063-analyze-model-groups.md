---
type: adr
title: "ADR-0063: Share model group editing between Analyze and Leaderboard"
description: "The selected grouping determines which editor Analyze shows, even when it draws Standard results."
resource: "web/src/components/leaderboard-model-groups.tsx"
tags: [adr, analyze, leaderboard]
status: stable
timestamp: "2026-12-22"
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

A Standard group bar also offers `Create model group` (2026-12-22). One click switches the
grouping and asks the shared controls for a new draft, which opens once the setup summary shows
the setup can change. The bar decides from what it already holds and reads no model setup, so
it can offer the button for a setup that turns out not writable; no draft opens then.
