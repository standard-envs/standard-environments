---
type: adr
title: "ADR-0049: Subscribe before the first cold leaderboard fallback"
description: "Visible cold reads can wait up to one second for live subscriptions. This covers leaderboard pages missing from Zero, comparison summaries and the group Analyze opens, Analyze model rows and Run scores."
resource: "web/src/lib/zero-leaderboard-page.ts"
tags: [adr, leaderboard, zero, live-events]
status: stable
timestamp: "2026-12-23"
sources:
  - "web/src/lib/zero-leaderboard-page.ts"
  - "web/src/lib/live-events.tsx"
  - "web/src/components/leaderboard-group-bar.tsx"
  - "web/src/components/leaderboard-model-groups.tsx"
  - "web/src/components/benchmark-analyze.tsx"
  - "web/src/components/analyze-board/analyze-board.tsx"
  - "web/src/data/custom-benchmarks-hooks.ts"
  - "web/src/data/run-groups-hooks.ts"
  - "web/src/lib/first-read-wait.ts"
  - "web/src/components/task-graded-runs.tsx"
related:
  - "okf/architectures/live-events.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/adrs/adr-0081-benchmark-group-notice-readers.md"
links:
  - "https://linear.app/standard-environments/issue/STA-901"
  - "https://linear.app/standard-environments/issue/STA-860"
  - "https://linear.app/standard-environments/issue/STA-1131"
  - "https://linear.app/standard-environments/issue/STA-1213"
  - "https://linear.app/standard-environments/issue/STA-970"
  - "https://linear.app/standard-environments/issue/STA-1229"
  - "https://linear.app/standard-environments/issue/STA-1288"
  - "https://linear.app/standard-environments/issue/STA-1240"
  - "https://linear.app/standard-environments/issue/STA-1304"
  - "https://linear.app/standard-environments/issue/STA-1352"
  - "https://linear.app/standard-environments/issue/STA-1353"
  - "https://linear.app/standard-environments/issue/STA-1433"
  - "https://linear.app/standard-environments/issue/STA-1034"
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
the Model group summary and Analyze's REST fallback for model rows. On a custom benchmark the
summaries wait on `benchmark_groups:<benchmark id>`
([ADR-0081](adr-0081-benchmark-group-notice-readers.md), 2026-12-22), on a dataset
on its comparison definition subject, and the rows wait on the leaderboard subject.
A reader whose benchmark page already has a stream open waits for the one that
adds this subject, within the same one-second deadline.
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

## Changing the Standard group in Analyze (2026-12-22)

The leaderboard subject names the benchmark or dataset. Changing groups changes the
page query key, but the stream can keep listening to the same subject.
Dropping it while Zero checks the next group made the next ready frame
repeat the page read. That second answer could refresh the summary, board
status and board even when the selection and scores stayed the same.

Standard Analyze now asks for the leaderboard subject with the group list
(STA-1433). On custom benchmarks and datasets it keeps the subject while
Zero checks or supplies a page. This applies to the current revision once
navigation is restored. A list or page refusal or leaving Standard ends
this extra subscription. Refused reads keep their usual recovery rules.

When Zero supplies a page, its row drives updates to the page and its
separate evidence. The subscription keeps the stream open for the next
pick. If that group has no stored row, its REST query follows the same
subject. A pick after admission needs no new ready frame. A pick before
admission still starts promptly and can read twice to catch up.

With no Zero URL, custom Analyze subscribes while the opening grouping
choice is pending. A linked page still starts as soon as Standard opens.
If it starts before coverage, the next ready frame still catches it up.

The earlier change for datasets
([STA-1353](https://linear.app/standard-environments/issue/STA-1353)) covered missing rows. A dataset's
page always names its group, and the first group has no id until the list answers. So
Zero was not asked for a row, the wait at the top of this record did not apply, and an
opening that read the page over REST read it and the list twice. Now one ready covers
both reads, with no added wait.

Before STA-1433, when Zero supplied the later group a dataset opened, the stream
reopened once without the leaderboard subject. The Leaderboard tab still avoids
subscribing early. In Analyze the former reopening cost little on a local stack.
It moved an administrator's first drawn board by a median of 9 ms
on about 725 (95% interval 1 to 16, 135 paired visits). With 100 ms of network delay the
median was 6 ms (-18 to 13, 55 pairs), which shows no difference.

For STA-1433 we timed a link to the first group in local Chromium, from
visit start until the first board heading appeared in the DOM. Each visit
had a fresh query cache, a simulated replica, 16 ms HTTP responses and a
35 ms stream handshake. Warm pages held the evidence in Zero. Cold pages
had no stored row. We ran the custom page with separate evidence after
the other four cases, using the same bundles and protocol.

We alternated which version ran first, excluded one warm-up pair per case
and kept all 40 measured pairs per case. The table gives the median change
in milliseconds (new minus old) and a conservative 95% interval from the
14th and 27th ordered differences. Each median stayed below the 10 ms limit.

| First board | Median (ms) | 95% interval (ms) |
| --- | ---: | ---: |
| Custom warm | +0.55 | −0.5 to +1.7 |
| Custom cold | −0.70 | −1.6 to +1.8 |
| Dataset warm | −0.25 | −2.9 to +0.9 |
| Dataset cold | −1.60 | −3.5 to +0.5 |
| Custom with separate evidence | +0.05 | −1.0 to +1.0 |

With separate evidence, picking an unstored group after admission took
one page read and no list read, down from two of each. The opening still
made two stream connections and read the page, list and board once each
and board status twice.

## Standard Metrics on a custom benchmark (2026-12-22)

When Zero delivers a page with separate trial evidence, the comparison reader
can give Metrics the group, partition, lineup and score flags while trials
load. Zero checks the viewer's key for that page version. Access to an
Analyze board alone grants no access to the leaderboard page.

With no group in the selection, Zero reads position zero. If that page ranks
nothing, Metrics waits for the summary, which may open another group
(STA-1240, below). With no partition, it reads the group's default. The stored page must match those choices or the
explicit choices, and a conflicting group summary displaces it. A refusal of
the summary or the named page also hides the early result. A fallback page GET
still needs a group ID. Until the summary supplies it, Refresh asks for the
summary. An unnamed GET would score the legacy comparison.

On a usable stored page, Standard Analyze reads the missing trials through
[`leaderboards.evidenceParts`](../architectures/zero-display-sync.md)
([STA-881](https://linear.app/standard-environments/issue/STA-881), 2026-12-30).
Metrics requests the rows selected for Task QA. SE Analyze requests the
ranked page and its incomplete rows together, since a run can supply more
than one row. Refresh still asks for the group list and skips the disabled
page read. A missing or invalid batch or an expired wait lets the named
REST page supply the trials.

The default group's stored page names no group, so its row's group ID stands in
([STA-1501](https://linear.app/standard-environments/issue/STA-1501)). Until then
that page was refused, and each rebuild took the default group's board off until
the full page had loaded. A page that names another group than its row is still
refused.

An open board now stays through a rebuild and changes in place. It starts over
when the new stored list has lost a run group or any of its attempts, because the
reader may have lost access to them. This holds for saved, default and dataset
groups. Zero holds the whole list, so a run group that only moves to another page
of 50 keeps the board. A reader on REST holds one page, so there the same move
starts the board over. A page still building is not compared: the finished one is
compared with the list before it. A page Zero withdraws counts as a loss too. A
board answer read before a loss is never drawn after it, from the cache included.
A model setup's board follows the same rule, comparing its saved groups' rows
from Zero or REST ([STA-1034](https://linear.app/standard-environments/issue/STA-1034)).

SE Analyze under Standard on a custom benchmark also keeps its list and open report
through a rebuild (2026-12-23). While the full page loads it lists the new stored
page's rows. A row whose evidence digest is unchanged keeps the trials of the last
full page, so its report and launch stay. The digest covers every trial and score,
and the server computes it alike for stored and REST rows. Any other row shows its
name and new count, with Loading… in place of its report and launch. A withdrawal,
another group, partition, page, benchmark, account or role, Refresh, and a failed or
refused read all forget the last full page. A first visit still waits for the full page.
Dataset SE Analyze lists runs. Custom Model groups wait for the whole setup's trials.

On a visible cold open from this split page, the first board status read
waits up to one second for `benchmark_analyses` on the current stream.
Otherwise the first ready frame can repeat the read. The subscription
still catches up after a late ready and follows later report changes.

## Model groups in Analyze (2026-12-30)

On a custom benchmark, the summary names the setup. Analyze takes its whole
stored page when it has a revision, is available and finished building,
and both the row count and the number of distinct saved IDs match the total.
Metrics can draw the lineup while the selected trials load. It asks Zero for
the selected groups' trials, defaulting to the first group with graded attempts.
Clearing the lineup requests no trials. SE Analyze needs the trials for every
group to tell which runs span rows. Unfinished groups already appear in the list.

A viewer without a usable page or evidence batch keeps the REST path
([STA-881](https://linear.app/standard-environments/issue/STA-881)).
Refresh rechecks the summary and skips a disabled rows query.
[Task QA](../architectures/task-qa.md) can finish a pending selection after
Analyze closes. Dataset Metrics still uses the stored page while waiting for
REST to supply the rows ([STA-1034](https://linear.app/standard-environments/issue/STA-1034)).
Dataset Analyze has no Task QA handoff, so it reserves nothing.

## The stored row's first delivery (2026-12-17)

The Standard summary refreshes when the shown page changes. The stored row's
first stamp is the page already read, so that delivery asks for no second
summary. A rebuild that commits between the cold summary read and that first
delivery is not re-read until the next change: the summary carries no stamp,
and comparing the server stamp with the browser receipt time proves nothing
(`zero-leaderboard-page.ts`). A later stamp, or the first group changing at the
same stamp, still asks for one fresh read.

## The group Analyze opens (2026-12-22)

With no group chosen, Analyze used to open the first saved group even when only
a later one had results. The group list now also names the group to open
([STA-1240](https://linear.app/standard-environments/issue/STA-1240)), because
the fallback page read needs that list to learn the first group's id. When the
first group has the results, or none has, the browser makes the same requests
as before. When a later group has them, it reads that group's page. The opened
group's first stored row counts as the page already read, so opening it asks
for no second list.

That group's page gets a wait of its own
([STA-1352](https://linear.app/standard-environments/issue/STA-1352)). A visit had one
wait, and the first group used it up before the page moved to the later one. Before
STA-1433, a stored first group on a custom benchmark ended the early subscription.
When the later group had no stored row, the page request and the new subscription
started together. The ready that followed read the page
again, and that answer read the list, status and board again.
The second read stays for a late ready, a change and a recovered stream.

On custom benchmarks and datasets, a reader who picks a group while Zero
checks the automatic opening skips that opening's stream wait (STA-1304).
This holds even if the reader explicitly picks the same group. Once Zero reports
no row, REST can start. Back still restores the group Analyze opened. An
initial link or remembered choice keeps the ordinary cold first read wait.

Metrics can draw a first group from Zero before the list answers (above). It does
so only when that group ranks a row, and the group then counts as the one the
visit opened. Drawing an empty one would read its board and then move the reader
to another. Its Metrics now start with the list instead, still before the trial evidence.

Two other designs were rejected. A Zero query would need a new published column,
and a viewer with no stored key would still need the REST answer. Opening each
group in turn from the browser would read one page for each empty group on every
visit.

## Run scores (2026-12-21)

On a visible cold open, Run scores subscribes to `scores` and the viewer's
`user_runs` before fetching rounds. Both share the one-second deadline. A stream
already listening for one subject may still need to open a replacement for the
other. Waiting for that stream lets the first read cover changes committed
before it started listening. Starting the read earlier meant that `ready`
queued a second read even when nothing changed.

## Imported task history (2026-12-22)

The task expansion's separate read of imported history took this wait for part of a day
(STA-1213). [STA-1077](https://linear.app/standard-environments/issue/STA-1077) removed that
read: an owner's imports arrive with the task's other runs, which start as soon as the task
opens or a bulk expansion comes into view or gets focus. No read in a task expansion uses this
wait now. A member with visible runs opens from its graded count even at zero or when a dash
stands for an unknown count, and a member without runs starts no read.

## Benchmark analysis history (2026-12-22)

SE Analyze subscribes to the viewer and benchmark while the workspace is open.
The benchmark history query runs when the reader expands the list. A visible
cold read waits for those two subjects under the same one-second deadline.
Previously the tab requested the list even when closed, and the first ready
frame could queue a second request behind it. Closing disables new reads.
Queued reports keep their own live subjects, and row reports load independently.

## Withheld own run groups (2026-12-30)

The Runs list (`useViewerRunGroups`, `web/src/data/run-groups-hooks.ts`) and the
custom benchmark settle refresh (`useGroupActivity` in `useMembersRefreshOnSettle`,
`web/src/data/custom-benchmarks-hooks.ts`) subscribe to `run_group:<id>` before a
visible cold `GET /run-groups` read for the viewer's own withheld groups.
`useViewerRunGroups` reuses `useLeaderboardRestEnabled` directly; `useGroupActivity`
uses `useFirstReadsEnabled` (`web/src/lib/first-read-wait.ts`) so each 50-group page
holds its own cold wait and 1-second deadline independently. Both keep `catchUp: true`
so late settlements, omitted subjects and reconnects still catch up.
