---
type: adr
title: "ADR-0049: Subscribe before the first cold leaderboard fallback"
description: "A visible cold leaderboard with an explicit missing Zero page, and a cold comparison summary or Analyze model-rows read, can wait up to one second for its live subject before its first REST read."
resource: "web/src/lib/zero-leaderboard-page.ts"
tags: [adr, leaderboard, zero, live-events]
status: stable
timestamp: "2026-12-17"
sources:
  - "web/src/lib/zero-leaderboard-page.ts"
  - "web/src/lib/live-events.tsx"
  - "web/src/components/leaderboard-group-bar.tsx"
  - "web/src/components/leaderboard-model-groups.tsx"
  - "web/src/components/benchmark-analyze.tsx"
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

## Summaries and Analyze model rows (2026-12-17)

Three more cold first reads now wait the same way: the Standard group summary,
the Model group summary and Analyze's model rows. The summaries wait on the
viewer's comparison definition subject and the rows on the leaderboard subject.
Before this, each read started before the server listened, and the ready that
followed read it again. On an Analyze cold load in production that meant the
3.4 MB model-groups read twice.

Analyze subscribes its rows' subjects under the summary's condition, so one
ready releases the summary and the rows. The rows keep their own wait for a
summary the Leaderboard tab already cached. On the Leaderboard tab, a Standard
view with no group named subscribes its page only after the summary answers, so
a cold load there waits for one more ready than before. Subscribing the page
earlier would reopen the stream on the warm Zero path. Each wait has its own
one-second deadline, so the extra wait is at most one second: a stream that
never sends ready delays the first scores by up to two seconds instead of one.

The summaries wait whether or not Zero holds a stored page, since they are REST
reads either way. On a warm board the table paints from Zero and the group
selector fills after the ready.

The Standard summary's read and definition subscription begin after comparison
navigation is restored, alongside the named page's startup. They do not wait for
Zero's page answer. Analyze starts them only once Model groups is neither
deciding nor on screen (`standardComparisonEnabled`), so a delayed opening
choice reads no Standard summary or page.

## The stored row's first delivery (2026-12-17)

The Standard summary refreshes when the shown page changes. The stored row's
first stamp is the page already read, so that delivery asks for no second
summary. A rebuild that commits between the cold summary read and that first
delivery is not re-read until the next change: the summary carries no stamp,
and comparing the server stamp with the browser receipt time proves nothing
(`zero-leaderboard-page.ts`). A later stamp, or the first group changing at the
same stamp, still asks for one fresh read.
