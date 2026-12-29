---
type: adr
title: "ADR-0026: Leaderboard Column Visibility"
description: "Leaderboard viewers choose visible columns for the current mounted table, with compact judge and contributor cells."
resource: "web/src/components/leaderboard-columns.tsx"
tags:
  - adr
  - benchmarks
  - leaderboard
  - ui
timestamp: "2026-12-09"
status: stable
sources:
  - "web/src/components/leaderboard-columns.tsx"
  - "web/src/components/benchmark-leaderboard.tsx"
  - "web/src/components/leaderboard-table.tsx"
related:
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/datasets/custom-benchmarks.md"
links:
  - "https://linear.app/standard-environments/issue/STA-335"
---

# ADR-0026: Leaderboard Column Visibility

## Status

Accepted for [STA-335](https://linear.app/standard-environments/issue/STA-335); implemented in PR #3791.

## Context

Wide leaderboard rows make comparisons difficult to scan, particularly when judge selectors
and contributor counts wrap across lines. Viewers need to choose the columns they want to see.

## Decision

Both the Library Standard leaderboard and the shared ranked table offer a Columns control.
Every column starts visible. Visibility stays in the mounted table and is not saved, so a fresh
mount shows all columns again. Hiding a column removes its heading and cells without changing
ranking, sorting, or stored results.

The workflow Step selector controls the extra step score column. Dataset Standard also shows an
original-rank column in team mode. These workflow columns sit outside the Columns menu.

The Library Standard table shows judge model names compactly, with full judge details on hover
or focus, and shows contributor names without task counts. The incomplete-round panel retains
its contributor counts. The two leaderboard tables use more neutral surfaces while keeping
action and status colors distinct.

## Alternatives considered

- Keep every column visible: the wide table remains difficult to scan.
- Save each viewer's selection: persistent preferences were not requested for this control.

## Consequences

A viewer can narrow either table without changing its data. The choice is reset when that table
is remounted; hiding a sorted column does not clear its sort.
