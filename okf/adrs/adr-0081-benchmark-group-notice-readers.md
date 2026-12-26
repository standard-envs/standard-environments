---
type: adr
title: "ADR-0081: Tell every reader of a benchmark that its groups changed"
description: "One subject per custom benchmark names a group or member change. The benchmark's read rule decides who may subscribe, and decides again before each delivery."
resource: "services/api/src/ge_api/services/live_changes.py"
tags: [adr, live-events, leaderboard, analyze, authorization]
status: stable
timestamp: "2026-12-26"
sources:
  - "services/api/src/ge_api/services/live_changes.py"
  - "services/api/src/ge_api/routers/live.py"
  - "services/api/src/ge_api/services/benchmark_access.py"
  - "services/api/src/ge_api/services/leaderboard_groups.py"
  - "web/src/components/leaderboard-group-bar.tsx"
  - "web/src/components/leaderboard-model-groups.tsx"
related:
  - "okf/adrs/adr-0049-leaderboard-first-read.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-970"
---

# ADR-0081: Tell every reader of a benchmark that its groups changed

A group save told the benchmark's owner and the accounts holding a share. An
operator without a share, a member of the benchmark's organization and a reader of a
published benchmark were not told. With a stored page on screen they kept the old
group list until a full reload
([STA-970](https://linear.app/standard-environments/issue/STA-970), reproduced live
on 2026-12-22).

## Decision

`notify_comparison_definition` also sends `benchmark_groups:<benchmark id>` for each
custom benchmark it is given. Nobody lists the readers. An open page asks for the
subject, and `readable_subjects` admits it when `benchmark_access` lets the account
read the benchmark, the rule the group list's own route applies.

Whether a private benchmark changed is itself private. The stream asks the rule again
before it delivers this subject, on the path that rechecks operator and owner subjects.
Until the rule answers, `held_with_guarded` holds the group notice and the viewer's
own notice for the same benchmark id in one frame. One save re-reads the group list
once. Other public notices can go out during that check.
A withdrawn share, an unpublish, a lost organization or operator role and a closed
account each end delivery, and no writer has to announce them. A refused subject
leaves the stream silently. An account that gets access back hears the subject from
its next stream. After a listener gap every stream gets the same empty `resync`,
changed or not. It names no benchmark, so the rule is not asked for it, and the list
read it starts is refused where access ended.

The recipient form of `comparison_definition` stays. It tells one account that its own
share was removed or reduced, and the benchmark's detail page follows it.

## Alternatives

- Send the bare `comparison_definition:<id>`. It admits any signed-in account, and a
  process still running the previous release would deliver it to a stranger.
- Name every reader in the writer. A published benchmark is readable by every account.
- Wait for the `leaderboard` subject. It fires when a stored page is rebuilt, which
  misses a reorder, and it admits any account that knows the id.

## Consequences

Each open page that shows the group list reads it once per change. Each open stream
that asked for the subject costs one credential check and one run of the read rule per
change. A save therefore makes every open reader read the list within about two
seconds, so the summary read of `read_groups` no longer builds the score evidence
query, which it used to build and drop; the editor's full read still needs it. On
2026-12-22 that took one summary read from about 130 ms to 23 ms of the API's CPU on
a small benchmark. Over production's 18 live custom benchmarks, timed read-only, the
median read then took 156 to 188 ms.

A public dataset needs no such subject: its public groups already use the
open dataset form, and only its creator reads a personal group.
