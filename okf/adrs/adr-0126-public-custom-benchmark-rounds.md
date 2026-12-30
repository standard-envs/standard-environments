---
type: adr
title: "ADR-0126: Withdraw custom benchmark rounds at commit"
description: "Revoke public and audience-specific Run scores grants together in pass 3 when their inputs change."
resource: "services/api/migrations/versions/20261230_public_benchmark_rounds.py"
tags: [adr, database, postgres, triggers, leaderboard, custom-benchmarks]
status: stable
timestamp: "2026-12-30"
sources:
  - "services/api/migrations/versions/20261230_authorized_benchmark_rounds.py"
  - "services/api/tests/test_authorized_benchmark_rounds.py"
  - "services/api/migrations/versions/20261230_public_benchmark_rounds.py"
  - "services/api/src/ge_api/db/tables/stored_rounds.py"
  - "services/api/src/ge_api/services/custom_benchmark_run_scores.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "services/api/tests/test_public_benchmark_rounds.py"
  - "services/api/src/ge_api/services/public_benchmark_round_inputs.py"
  - "services/api/src/ge_api/services/authorized_analyze_grants.py"
  - "services/api/src/ge_api/services/public_benchmark_rounds.py"
  - "services/api/src/ge_api/services/board_keys.py"
  - "services/api/tests/test_public_benchmark_round_worker.py"
  - "services/api/tests/test_ask_consumer.py"
  - "web/src/data/custom-benchmark-rounds-client.ts"
  - "web/src/data/custom-benchmark-rounds-zero.test.tsx"
  - "services/zero/src/queries.ts"
  - "services/zero/tests/handler.test.ts"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/adrs/adr-0058-custom-benchmark-rounds-freshness.md"
  - "okf/architectures/analyze-board.md"
  - "okf/datasets/custom-benchmarks.md"
links:
  - "https://linear.app/standard-environments/issue/STA-870"
---

# ADR-0126: Withdraw custom benchmark rounds at commit

A held ungraded trial can become owner-only while the benchmark stays public,
the scores stay the same and the group revision stands still. A grant to read
the benchmark cannot authorize that stored answer.

## Decision

Keep one complete, unfiltered answer per benchmark in `public_benchmark_rounds`.
Its presence grants the page to the audience named by `key`. Give each answer
a fresh `page_version`. Keep the authorized header generation, calculation time
and request sequence separate from the JSON response.

In a read-only repeatable snapshot, `public_rounds_answer` requires a public,
unarchived benchmark outside deletion. It uses a fresh contributor without
personal rights and the GET's `checked_stored_rounds` check. The trial, run,
task and freshness rules follow [ADR-0058](adr-0058-custom-benchmark-rounds-freshness.md).
A missing header, failed coverage, mismatched header identity, invalid row or
failure payload, or incomplete result leaves no answer. A complete empty page
has total zero and limit one. REST keeps its caller, window, group filter and
live fallback.

Revision `870b4f16be38` adds `authorized_benchmark_rounds` alongside the
public answer. Each benchmark and audience key can hold one complete answer
with its own priority, page version and proof fields. Priority 4 requires an
organization ID. Other priorities leave it null. The migration creates the
table empty.

## Withdrawal

Revision `870a4f16be37` seeds requests for existing live public headers. Its
`_SOURCES` registry pairs each source projection with the endpoints to capture.
Statement triggers collect inserts including COPY, deletes including cascades,
and both sides of changed projections on updates. The transaction deduplicates
these endpoints in `public_benchmark_round_pending` and starts the existing
revision marker even for changes that leave the counter untouched.

Header, child, benchmark, membership, run group and board changes can name a
benchmark directly. The reverse index on `public_benchmark_round_watches`
also finds dependent benchmarks by kind and source ID. Watch the accounts
and identities of the owner and each direct recipient, including those currently
denied access. Also watch related benchmarks, tasks and families, board marks,
groups, slots, jobs and trials. Include absent inputs and both membership
arms so a new execution, grade or permission can change a denied answer.
A truncate loses the old IDs, so it targets the benchmarks known through
grants, requests or watches.

Revision `870b4f16be38` captures benchmark and task share changes by resource
and recipient. Changing `can_edit` alone leaves the read grant intact.
A benchmark share targets the benchmark and other pages that watch it.
Organization membership changes target the organization and the user's
pages. Organization kind, account role, task contributor, group, job and
trial submitters, and organization assignments on benchmarks, tasks, groups
and jobs also enter the comparisons.

After the revision upsert in [pass 3](adr-0054-deferred-settlement-lock-order.md),
pending work takes transaction advisory lock `(870, 1)`. The following READ
COMMITTED statement matches targets, deletes grants from both tables and replaces each
outstanding request in `public_benchmark_round_asks` with a fresh sequence,
including when the grant was already absent. Archiving withdraws both
kinds of grant because the set of runs the reader can see may change.
The rounds projection has no foreign keys to lock earlier sources.
Request writes wake the page-key consumer at commit.

## Register before answering

At startup the control worker skips benchmarks under deletion and pages with
a public grant. It requests stored pages with no authorized grant and those
with direct shares but no priority 3 grant. It preserves pending requests.
If every recipient is refused, the next startup can ask again.

The worker drains each benchmark separately. For a stored header on a
benchmark outside deletion, it lists dependencies in a read-only
repeatable snapshot. It watches the held tasks' families even when the
score queue is empty. A new queue entry can change the answer's flags
without changing the header.

Include groups outside the stored page when checking for extra runs.
Watch the organizations of the benchmark, related groups, jobs and task
versions even without a current membership. Include regrades and their
source jobs so a task change or a new draft binding can revoke the answer.

If any dependency lacks a watch, the worker adds the missing watches,
keeps the existing ones and advances `request_seq`. That update wakes a
fresh pass. A change that committed before the first watch becomes visible
in the new snapshot. Once the watches cover the inputs, the worker calls
`public_rounds_answer` in the same snapshot that listed those inputs.

## Check each audience

A successful signed-in answer takes precedence. Otherwise the worker
resolves the active owner and checks the [Analyze audiences](adr-0125-authorized-analyze-board-grants.md)
with `checked_stored_rounds` for the complete page. Without an active owner
it writes no authorized grants.

1. Check the owner with their current role.
2. Check an operator with no personal runs.
3. If a View or Edit share exists, check a contributor with that read grant.
4. For an unarchived benchmark in a shared organization, check a contributor
   with membership in that organization.

A sharee may see a private run hidden from the stand-in. On private or
archived benchmarks, the stand-ins for priorities 2–4 therefore require
every group to be visible to the owner and `rounds_candidates` to return
an empty list for the owner's unfiltered page.
Live public benchmarks use the shared run scope. Viewer-specific checks
for missing trials bind the reader's identity and share or membership
on each call.

Without a public or `bench:<id>` answer, the worker checks each direct
recipient who can sign in, excluding the owner and operators. It runs
`checked_stored_rounds` for that reader even when a group is hidden from
the owner. A successful check grants the complete stored page with its
flags under `user:<recipient>` at priority 3 with no organization. A refusal
leaves that reader without an individual grant. The worker never publishes
the live fallback. Removing a share withdraws the user grant in pass 3 of
the same transaction.

## Publish under the withdrawal lock

For registration and publication, a short READ COMMITTED transaction takes
ACCESS SHARE on `custom_benchmarks` and `stored_benchmark_rounds` before
advisory lock `(870, 1)`, so a truncate can finish pass 3. A separate
statement after the wait checks the request sequence, live scope, header
generation and computation time. A missing or replaced request ends the
pass for that benchmark. A scope or header mismatch on the same request
leaves it for retry.

The worker replaces both sets of grants, retires obsolete watches and
acknowledges the matching sequence in one commit. Denied pages keep their
watches. Deletion or a missing header retires them. Benchmark and header
changes request a new pass directly.

## Delivery

Publish `benchmark_id`, `key`, `page_version` and `answer` of both tables, plus
`priority` and `organization_id` of `authorized_benchmark_rounds`. The header
generation, calculation time and request sequence stay in PostgreSQL.

`customBenchmarks.rounds` selects one benchmark's public answer and checks its
key against the viewer's stored keys. `customBenchmarks.authorizedRounds` returns
one audience answer, ordered by priority and then key:

- An operator, who holds `audience:evidence`, matches their own user key and
  that key. They hold no `bench_owner:` key, even for a benchmark they own, so
  this rule keeps them off the member answer.
- Anyone else matches their own user key, the benchmark's share key while
  `custom_benchmark_shares` has their row, and a member key while
  `organization_members` has their row for the grant's organization. These two
  checks close a removed reader's answer before their stored keys refresh.
- A holder of `bench_owner:<benchmark_id>` loses the share and member keys, as in
  [ADR-0125](adr-0125-authorized-analyze-board-grants.md). An owner without an
  answer of their own reads REST, never a sharee's page.

The Run scores tab opens both reads at once. The worker stores public or
authorized answers and never both, so no answer is sent twice. The tab takes a
valid public answer first, then a valid authorized one, and a complete empty
page counts as an answer. When an answer is withdrawn, the tab hides it and waits
for a read that is still pending, up to that read's own deadline. With neither
answer it uses the [checked REST read](../architectures/zero-display-sync.md#custom-benchmark-run-scores).
Opening the authorized read only after the public one settled was rejected: it
adds a round trip to every private page.
