---
type: adr
title: "ADR-0129: Withdraw ordinary-reader leaderboard grants at commit"
description: "Give Standard and Model reader pages private input watches and rebuild requests beside the owner projections in pass five."
resource: "services/api/migrations/versions/20261230_reader_page_grants.py"
tags: [adr, database, postgres, triggers, leaderboard, zero]
status: stable
timestamp: "2026-12-30"
sources:
  - "services/api/migrations/versions/20261230_reader_page_grants.py"
  - "services/api/src/ge_api/db/tables/analyze_stats.py"
  - "services/api/src/ge_api/services/stored_page_flags.py"
  - "services/api/src/ge_api/services/ordinary_reader.py"
  - "services/api/src/ge_api/services/reader_page_grants.py"
  - "services/api/src/ge_api/services/reader_changes.py"
  - "services/api/src/ge_api/services/run_group_membership.py"
  - "services/api/tests/test_reader_page_grants.py"
  - "services/api/tests/test_campaign_keys.py"
  - "services/zero/src/queries.ts"
  - "services/zero/src/schema.ts"
  - "services/zero/src/permissions.ts"
  - "web/src/lib/zero-leaderboard-page.ts"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/adrs/adr-0056-benchmark-reader-totals.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/live-events.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-881"
---

# ADR-0129: Withdraw ordinary-reader leaderboard grants at commit

## Context

A direct share can outlive the evidence it covers. For example, a sharee can launch
a private run after the ordinary-reader page was built. REST checks for that extra
evidence at read time ([ADR-0056](adr-0056-benchmark-reader-totals.md)).
A stored grant needs to disappear in the commit that changes the answer.

## Decision

Revision `881ae12f63b4` separates reader grants from `analyze_page_keys`.
`analyze_reader_page_grants` maps a board and key to a page version, its selection
fields and an `updating` bit. The publisher must reserve this path for direct
`bench:<benchmark_id>` shares outside live publication and exclude owners from
the reader result. The schema alone confers no access.

Keep watches in `analyze_reader_page_inputs`, including while the grant is absent.
The publisher must register dependencies under lock `(1034, 1)`, recheck them
in a fresh snapshot and acknowledge the generation it read. Watch the benchmark,
its groups, linked jobs and trials, covered task versions, organizations and
accounts. Include groups outside the displayed results. For the following
additional watches, cast the MD5 of the concatenated text to UUID.

| Prefix | Append | Change |
| --- | --- | --- |
| `reader_page/` | Benchmark UUID | Group, benchmark share or benchmark definition |
| `reader_family/` | `jsonb_build_array(org, name)::text` | Task version in a covered family |
| `reader_task/` | Task UUID | Task share |
| `reader_user/` | User ID | Account permissions |
| `reader_group/` | Run group UUID | Launch or replacement job link |
| `reader_root/` | Root agent job UUID | Trial outcome linked to that root |

The separate prefixes let a new group or task version reach a reader without
withdrawing an owner grant through the benchmark or score-family watch.
After taking the pass-five lock, `settle_public_analyze` finds watches matching
withdrawals or archives. It removes the affected grants and advances one
`analyze_reader_page_asks` generation per board, even for a watched board
without a grant. A source truncate captured by `pa_truncate` targets every
watched or granted reader board. A score queue change alone leaves grants in place.

The publisher requires an active ordinary direct share on an unarchived,
non-deleting benchmark outside live publication. It refuses a benchmark whose
non-owner submitters have private or unapproved groups, owner-only rooted
trials or private rooted jobs. It also refuses hidden versions of the page's
task families, including sibling Standard partitions, unless the benchmark
owner authored the version and it has no task share, other benchmark membership,
shared organization or public-fork visibility. A personal organization confers
no member access. REST keeps checking the individual reader.

Each writer flushes the page and its evidence parts, takes the pass-five lock,
and stores the grant for an eligible page in the same commit. The control worker registers
missing watches before reading admission again, and discards a result whose
ask generation changed. A change routed to reader debt sets the grant's
`updating` bit. A fresh page clears it.

### Delivery through Zero

`leaderboards.readerPage` and `leaderboards.readerModelPage` join a grant
on benchmark, board and page version. The server requires the benchmark's
`bench:<id>` key and a current share for the viewer. The user's replicated
`permissions_generation` must match the generation read with the keys.
The benchmark must be private, unarchived and outside deletion.
The server excludes the owner by user ID and by `bench_owner:<id>`, operators
by `audience:evidence` and members by a matching `org_member:` key on the
benchmark. A direct share does not override these exclusions.

For Details and Analyze, `readerBenchmarkId` selects the same grant check
in `leaderboards.evidence` and `leaderboards.evidenceParts`. The requested
board, version and selection must still match the reader page. Each part
name must identify evidence for that version.

## Consequences

The migration creates empty tables. The worker seeds missing grants from
stored pages at startup, skipping deleting benchmarks and preserving pending
asks. Reader evidence is stored as versioned board parts and kept inline for
REST. On a surviving board a page version change drops the old evidence prefix
and preserves the new one. Zero publishes the grant and the display columns
of both reader tables. Coverage arrays, inline evidence, generation stamps,
input watches and rebuild requests stay private.
