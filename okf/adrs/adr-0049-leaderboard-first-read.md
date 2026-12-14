---
type: adr
title: "ADR-0049: Subscribe before the first cold leaderboard fallback"
description: "A visible cold leaderboard with an explicit missing Zero page can wait up to one second for its live subject before its first REST read."
resource: "web/src/lib/zero-leaderboard-page.ts"
tags: [adr, leaderboard, zero, live-events]
status: stable
timestamp: "2026-12-14"
sources:
  - "web/src/lib/zero-leaderboard-page.ts"
  - "web/src/lib/live-events.tsx"
  - "web/src/components/leaderboard-group-bar.tsx"
  - "web/src/components/leaderboard-model-groups.tsx"
related:
  - "okf/architectures/live-events.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-901"
  - "https://linear.app/standard-environments/issue/STA-860"
---

# ADR-0049: Subscribe before the first cold leaderboard fallback

[STA-901](https://linear.app/standard-environments/issue/STA-901) permits up to one
second before a visible cold Standard or Model group page sends its first REST
read after Zero explicitly reports no stored row. The browser subscribes first.
A current ready frame that covers the exact subject releases the page. Omission,
stream failure or absence, and the one deadline also release it.

The ordinary subscription stays active. An idle query starts once coverage is
known, and reads already running or answered still catch up. A stored page that
arrives meanwhile still supplies the page. Warm, withdrawn, refused, hidden,
historical, or unsupported cuts retain their established fallback behavior.
Definitions and editor choices retain their own reads and subscriptions.
