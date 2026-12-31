---
type: architecture
title: "Catalog search index"
description: "A Tantivy index of the public catalog and published Community benchmark members, copied to each API process, so a text search reads no task text from Postgres, and the per-benchmark word sets the same build stores for the Library search; how they are built, stored, refreshed and rebuilt by hand."
resource: "services/api/src/ge_api/services/catalog_search.py"
status: draft
tags: [architecture, search, catalog, benchmark-builder, performance]
sources:
  - "okf/research/catalog-search-bakeoff-2026-11-09.md"
  - "okf/architectures/benchmark-builder.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/catalog_search.py"
  - "services/api/src/ge_api/services/catalog_search_build.py"
  - "services/api/src/ge_api/db/tables/catalog_search.py"
  - "services/api/src/ge_api/services/search_v2_revisions.py"
  - "services/api/migrations/versions/20261231_standalone_search_marks.py"
  - "services/api/tests/test_standalone_search_marks.py"
  - "services/api/migrations/versions/20261231_withdraw_search_rows.py"
  - "services/api/tests/test_withdraw_search_rows.py"
  - "services/api/migrations/versions/20261229_search_v2_revisions.py"
  - "services/api/migrations/versions/20261229_public_score_storage.py"
  - "services/api/tests/test_public_score_storage.py"
  - "services/api/tests/test_search_v2_revisions.py"
  - "services/api/migrations/versions/20261109_catalog_search.py"
  - "services/api/migrations/versions/20261229_catalog_search_changes.py"
  - "services/worker/src/ge_worker/catalog_search.py"
  - "services/worker/src/ge_worker/workflows/catalog_search.py"
  - "services/api/tests/test_catalog_search_index.py"
  - "services/api/tests/test_catalog_search_build.py"
  - "services/api/tests/test_catalog_search_holder.py"
  - "services/api/src/ge_api/services/publication_search.py"
  - "services/api/migrations/versions/20261209_benchmark_search_chunks.py"
  - "services/api/tests/test_publication_search.py"
  - "scripts/generate_search_words.py"
  - "scripts/search-words.generated.json"
  - "services/zero/src/search-words.generated.ts"
  - "web/src/data/__fixtures__/search-words.json"
  - "services/api/tests/test_generate_search_words.py"
  - "web/src/data/search-words.generated.test.ts"
  - "services/api/migrations/versions/20261216_library_search_metadata.py"
  - "services/api/tests/test_library_search_metadata_migration.py"
  - "services/api/src/ge_api/services/search_v2_projection.py"
  - "services/api/tests/test_search_v2_projection.py"
  - "services/api/src/ge_api/services/search_v2_build.py"
  - "services/api/tests/test_search_v2_build.py"
  - "services/api/src/ge_api/services/search_v2_reader.py"
  - "services/api/tests/test_search_v2_reader.py"
  - "services/api/src/ge_api/services/search_v2_query.py"
  - "services/api/tests/test_search_v2_query.py"
  - "services/api/migrations/versions/20261229_search_v2_index_versions.py"
  - "services/api/migrations/versions/20261231_benchmark_search_tables.py"
  - "services/api/tests/test_benchmark_search_tables.py"
  - "services/api/src/ge_api/services/search_v2_sync.py"
  - "services/api/tests/test_search_v2_sync.py"
  - "services/worker/src/ge_worker/search_v2.py"
  - "services/worker/tests/test_search_v2_activities.py"
  - "services/worker/src/ge_worker/search_v2_build_job.py"
  - "services/worker/tests/test_search_v2_build_job.py"
  - "services/worker/src/ge_worker/workflows/search_v2.py"
  - "services/worker/tests/test_search_v2_workflow.py"
  - "services/api/src/ge_api/routers/search.py"
  - "services/api/tests/test_search_v2_http.py"
  - "web/src/data/search-v2-client.ts"
  - "web/src/data/search-v2-client.test.ts"
  - "services/api/src/ge_api/services/zero_search_build.py"
  - "services/api/tests/test_zero_search_build.py"
  - "services/api/src/ge_api/services/zero_search_codec.py"
  - "services/api/tests/test_zero_search_codec.py"
  - "web/src/data/zero-search-codec.ts"
  - "web/src/data/zero-search-codec.test.ts"
  - "web/src/data/zero-ranked-search.ts"
  - "web/src/data/zero-ranked-search.test.tsx"
  - "web/src/data/zero-search-hydration.ts"
  - "web/src/data/zero-search-views.ts"
  - "web/src/components/search/types.ts"
  - "web/src/components/search/SearchMatchReasonBadge.tsx"
  - "web/src/components/search/SearchMatchReasonBadge.test.tsx"
  - "web/src/data/__fixtures__/zero-search-golden.json"
  - "web/src/data/search-v2-url.ts"
  - "web/src/data/search-v2-url.test.ts"
  - "web/src/data/search-v2-hooks.ts"
  - "web/src/data/search-v2-hooks.test.tsx"
  - "web/src/app/(app)/benchmarks/ranked-results.tsx"
  - "web/src/app/(app)/benchmarks/tasks/page.tsx"
  - "web/src/app/(app)/benchmarks/tasks/task-search-index.tsx"
  - "web/src/app/(app)/benchmarks/tasks/task-search-index.test.tsx"
  - "web/src/components/search/SearchFacetFilterBar.tsx"
  - "web/src/components/search/SearchFacetFilterBar.test.tsx"
---

# Catalog search index

The [Cloud Run job](gcp-control-plane.md#search-v2-build-job) writes ranked
search rows to PostgreSQL ahead of Zero publication. The API leaves the
Tantivy pair unloaded. During this rollout the ranked endpoints report
`503 search_unavailable` when they need the pair. The Library can still
use standard catalog matching without advanced filters. The pair, loading
and HTTP ranking sections below describe the legacy code paths.

## Ranked search tables for Zero

The schema for the [ADR-0119 amendment](../adrs/adr-0119-ranked-dual-tantivy-search.md#amendment-on-2026-12-31)
stores word scores and packed hits in `benchmark_search_words`, and counts and packed
ordinals by axis in `benchmark_search_facets`. `task_search_keyed` uses an exact
task-version foreign key. `benchmark_search_digests` records each publication's build
digest. Fill the three reader tables before deploying the
[Zero publication and queries](zero-display-sync.md#ranked-search-queries).
`benchmark_search_digests` and `benchmark_search_stale` stay out of the publication.

Changes to dataset text, publications, membership, pinned task versions,
member metadata, MCP names, search metrics, taxonomy assignments and finished
trials or outcomes append IDs to `benchmark_search_stale`. The queue can retain a
deleted publication's ID. A pinned task's visibility, review state or supersession
can mark its current publication. Writes that append marks send
`search_v2_content_changed` at commit. An outcome update
that sets just `projected_at` skips the trigger.

Migration `9a25b0eb8b98` adds the all-zero UUID to the queue as the mark for tasks
outside current publications. It replaces ten trigger functions and takes no lock on
an application table. These changes append the mark:

- A task version, its metadata, MCP names or search metrics added, edited or deleted
  when no current publication pins that version. Taxonomy assignments match on the task
  ID, having no digest.
- A finished outcome whose task, or whose root trial's task, is in no current
  publication, if its job holds a key in `run_visibility.account_run_keys`.
- One of those keys added to or removed from a job with an authoritative outcome.
- A `task_run_times.TIMINGS` value changed on a run whose authoritative outcome's job
  holds one of those keys.
- A run return added, removed or pointed at another task.
- A job's first purge, if an authoritative outcome graded by that job or rooted in one
  of its trials belongs to a job holding one of those keys.
- A truncate of any table behind these ten functions, which also marks every publication.

A run without one of those keys appends no all-zero mark through its outcome, timings or
purge. Its finished outcome on a pinned task still marks that publication. A task that
leaves a current publication marks the publication, so the writer must refresh
standalone tasks on every build. A retry whose job status changes after its outcome
commits waits for the next build.

Packed rows hold words and ordinals from every visible task, so a reader cannot filter
one task out of them. When a pinned task loses `audience:signed_in` in `task_keys`,
the trigger `benchmark_search_withdraw_narrow` (migration `4d2c9b7ea615`) deletes the
words, facets and digest of every publication that pins it, and marks each one, in the
same transaction. Those benchmarks leave ranked search until the next build, which
someone must run by hand while automatic builds are off. Losing any other key deletes
nothing. A task that leaves `benchmark` visibility but keeps the signed-in key, such as
one that becomes `listed` and accepted, stays in the packed rows until the next build.

## Search v2 input revisions

A change to shared index inputs advances `content_generation` and sends
`search_v2_content_changed` at commit. Grants, revocations and changes to
live results advance `access_generation` and send `search_v2_access_changed`.
Both channels carry empty payloads. These revision counters describe the
legacy pair. A content notice now prompts a check for
[pending work](#publishing-and-refreshing-search-v2).

Migration `e7c153e1bd42` routes the inputs from `a2f7c4e91d68` and
`d3a8b62f10ce` in `_ROUTES`. Statement triggers check matching rows on
insert and delete and compare watched columns on both sides of an update.
Truncation advances the counters assigned to the table.

- Canonical publication selection takes the newest `created_at` per name,
  breaking ties by descending dataset ID. Content includes both stored run
  counts, the selected dataset’s organization and description, and exact
  membership pins visible to anonymous readers.
- Community benchmarks must be public, unarchived and not being deleted.
  Publishing and withdrawing a benchmark both advance content. Tasks enter
  the pair through benchmark visibility or Community membership without
  an unapproved generated origin. Metadata must match the task ID and
  digest. Assignment changes on shared tasks can advance content. Taxonomy
  labels come from the packaged registry, so editing the database registry
  has no direct effect on the pair.
- Private task and Community edits invalidate live results. So do watched
  changes to jobs, trials, outcomes, retry slots, run returns, timing
  measurements and audience keys. The filters follow `task_run_times.TIMINGS`
  and `run_visibility.account_run_keys`. The `trial_outcomes` row trigger
  ignores updates to `projected_at` alone and coalesces watched changes
  from updates into one access increment per transaction.
- Raw [score snapshots](../adrs/adr-0120-public-task-score-adapters.md#snapshot-identity-and-search-metrics)
  send no direct revision notice. Changes to public metrics on shared task
  versions or selected publications advance content. Other metric changes
  advance access. Updating just `updated_at` changes neither revision.

Writers take a free row in `search_v2_revisions` with `FOR UPDATE SKIP LOCKED`
or insert one when none is available. `read_search_v2_revisions(session)`
sums both columns in one query, returning zero for each on an empty table.
Two writers can commit in either order and each commit increases the sum
of the counters it changed.

## Search v2 index pair

This section describes the retained Tantivy helpers. The Cloud Run job
uses the [Zero writer](#publishing-and-refreshing-search-v2) instead.

`publish_search_v2_index` reads revisions, current benchmarks, public
benchmark metrics, streamed memberships and streamed tasks in one
`REPEATABLE READ READ ONLY` transaction inside `search_v2_pair_directory`.
Catalog and metric triggers take compatible `ROW EXCLUSIVE` locks on
`search_v2_index_versions` before checking scope. The builder takes a
`SHARE` lock inside a savepoint before its first read, which on PostgreSQL
18 requires `UPDATE`, `DELETE`, `TRUNCATE`, or `MAINTAIN` privilege on
`search_v2_index_versions` (granted via
`infra/control-plane/scripts/grant_runtime.sql` or
`infra/control-plane/scripts/grant_search_v2_build.sql`, not to
`SELECT`-only roles). If a task goes public while a private metadata edit is open, the
builder waits for the edit to commit or roll back. Reading the revisions
pins the snapshot. The builder rolls back and releases the savepoint to
let writers proceed before it reads the catalog. Handlers for raw runs and
score snapshots skip this lock. Memberships and tasks stream in 1,000-row
partitions (`_BATCH_ROWS`) with public `task_search_metrics` loaded per
batch, and each batch's projection and `IndexWriter.add_document` calls
run off the asyncio event loop via `shielded_thread`. After the read-only
transaction closes, the builder clears its membership map, commits and
merges the Task index, projects and writes the Benchmark index, counts
unpacked bytes and uploads the pair archive and manifest to CAS.

`read_search_v2_build_snapshot` selects both public and signed-in run
counts. Its task query includes benchmark tasks and published Community
members. Membership uses anonymous visibility. Empirical metrics come
from `task_search_metrics` and `benchmark_search_metrics` with
`audience = 'public'`. Builds skip raw timings. Both ranked surfaces read
`task_run_times` live for the viewer’s audience. The writer accepts observed
runtimes in supplied snapshots. The anonymous viewer query omits
Community-only tasks and signed-in counts.

The writer uses the projection registry for positional text, raw terms
and numeric fields (`SEARCH_V2_SCHEMA_VERSION = 3`). Both indexes store
normalized text by field for scoring after authorization. A task keeps its
exact organization and separate `skills` and `mcp_hints` positions
alongside the combined `metadata_text`. Empirical metric fields
(`empirical_source`, `empirical_model_count`, `empirical_strongest_score`,
`empirical_weakest_score`, `empirical_mean_score`,
`empirical_difficulty_band`, `empirical_typical_runtime_sec`, plus
`empirical_scored_task_count` and `empirical_total_task_count` on
benchmarks) are indexed as raw or numeric fast fields separately from
declared `difficulty` and `declared_agent_timeout_sec`. Missing metrics
and unknown runtimes leave their Tantivy fields empty; runtime-only rows
index `empirical_model_count = 0` and `empirical_typical_runtime_sec`
while leaving score and band fields empty. Membership edges give each
benchmark its `member_task_count` and each exact `(task_id, digest)`
its `member_dataset_ids`, including pinned superseded versions.

`store_search_v2_snapshot` archives `benchmark/` and `task/` together in
the CAS. It then stores a separate JSON `SearchV2Manifest` with the archive
digest, unpacked file bytes, record and membership counts, build time,
versions and both revisions. The caller receives the manifest and its
own digest. The v1 reader still uses `catalog_search_indexes`.

`needs_rebuild` reports the first change in schema version, normalizer
version or taxonomy registry digest, then checks for a higher content
generation. A label edit changes the digest even under the same taxonomy
version. An access revision alone leaves the pair usable under live
permission checks.

## Publishing and refreshing Search v2

With [automatic builds](../runbooks/main-vm.md#search-v2-build-job) enabled,
the API checks for work on startup, LISTEN reconnect and content notices.
Any stale mark or current publication missing a digest warrants a request.
The worker checks again before launching the job and after the named
execution succeeds. Outstanding work or a new ask prompts another check.
The API ignores late `search_v2_index_ready` notices. Access notices still
[wake subscribers](live-events.md). The v1 workflow remains separate.

The job runs `python -m ge_worker.search_v2_build_job`. Its `--selftest`
checks imports. For a manual build use `uv run ge-ingest zero-search-build`.
Both take the same advisory lock. The builder plans a full
[metrics rollup](../adrs/adr-0120-public-task-score-adapters.md#audience-separated-search-metrics-rollup)
and reads `benchmark_search_stale` mark IDs in a `REPEATABLE READ READ ONLY`
transaction, applies metric diffs when non-empty in a `READ COMMITTED`
transaction, and then reads marks and catalog data in a new
`REPEATABLE READ READ ONLY` snapshot.

- Rebuild marked current publications and those missing a digest. Include
  siblings that share a task with a changed publication and repair differences
  between stored and current sharing after withdrawals. Use `--full` to
  recompute every current publication, including after a codec change
  that produces no database mark.
- Pack exact pins with benchmark visibility, preserving their ordinals
  and superseded status. A shared task belongs to at least two distinct
  current publications. Use `signed_in` metrics for
  task and benchmark documents.
- Refresh non-superseded tasks outside current pins on every build,
  including a wake with the all-zero dataset UUID. A pin hidden by a
  visibility change stays out of the keyed rows while still pinned.
- Skip matching digests. Otherwise compare stored values in Python and
  commit changed words, facets and the digest together per publication.
  Remove retired projections and write keyed changes in task batches.
- Take a per-publication advisory lock before changing or removing packed
  rows. The withdrawal trigger takes it too. Under the lock, read the visible
  pins again. If a packed task is no longer among them, write nothing for that
  publication. The change that hid it left a mark after the snapshot, so the
  next build picks it up.
- After the writes commit, delete the exact mark IDs visible both in the
  rollup read snapshot and in the catalog snapshot. Marks added after the
  rollup read snapshot (including trigger marks from metric writes) remain
  for a follow-up pass; a run with zero metric diffs skips the metric write
  transaction and drains all covered marks. A lower ID can commit late and
  still need another pass.

## Loading a Search v2 pair

`SearchV2Holder.load` loads one manifest at a time. It skips the
active digest and ignores a lower content generation. The reader checks
the manifest size against `SMALL_OBJECT_BYTES`, verifies the CAS stream
and rejects an incompatible schema, normalizer or taxonomy before extraction.

The reader and builder use separate scratch roots. Before staging, each
tries to lock its root exclusively without waiting. On success it removes
leftover directories named with 32 lowercase hexadecimal digits, skipping
symlinks. If the lock is busy it skips cleanup. In either case it takes a
shared lock before creating a directory and holds it through cleanup after
upload, a failed load or the last reader’s release. A crashed process drops
its locks, so the next exclusive owner can reclaim the space.

The staged archive and incoming files must fit in the free space on the
reader filesystem. In the API container, v1 and other scratch files share
the [API's tmpfs](../runbooks/main-vm.md#host-state-none-2026-10-05). By default the reader imposes
no separate scratch budget. If the caller sets `budget_bytes`,
the incoming bytes plus existing files under the reader root must also
fit that budget. Existing files include leftovers from failed cleanup.

The reader checks unpacked bytes, both schemas and both document counts
before swapping the pair. A failed extraction or validation leaves the
active pair in place.

Use `async with holder.acquire()` to keep both directories until the
search finishes. A swap or shutdown releases the holder's reference.
The last release starts cleanup. The reader logs a removal error without
changing the search or load result. Without an active pair, acquisition
raises `SearchV2Unavailable` (503).

Each page reads live revisions and calls `bind_revision` on the leased
pair. The resulting revision's
`accepts` check compares the manifest digest, indexed content generation
and live access generation with the cursor. A higher live content
generation appears separately as a rebuild reason. Callers still need to check
viewer scope, query, order and live permissions as
[ADR-0119](../adrs/adr-0119-ranked-dual-tantivy-search.md) requires.

## Ranking a Search v2 page

`query_search_v2` leases the pair and reads permissions and revisions in
one read-only repeatable-read transaction per page. Tantivy returns
candidates ordered by ID. A filter on IDs would still leave hidden
documents in Tantivy's BM25 statistics, so the service computes BM25
over qualifying records after authorization. It uses the registry's
field weights and adds 12 for a multiword title phrase.

For an empirical difficulty filter, `task_ids_in_bands` joins visible
task versions to the viewer's audience metrics by ID and digest.
PostgreSQL trims the stored bands with Python's whitespace set and
returns IDs matching any selected band.
Those IDs restrict both the Tantivy search and the signed-in viewer's
additional tasks before the service decodes any task documents.

For shared hits, the service checks visibility in batches and checks
the indexed digest against the live task. When content generations
match, it reads scoring text and exact facets from the index. When they
differ, it projects the candidate rows again. This live projection also
serves visible tasks outside the shared catalog. Its SQL reads the
`judgment`, `declared` and `mcp` sections of metadata and restricts taxonomy
assignments to the batch. Index collection, task projection, task metric
validation and ranking run off the event loop.

For benchmark and scoped task searches, PostgreSQL groups current
publication IDs by candidate task after checking the pinned digest and
viewer access. For each matching benchmark, a separate count of distinct
visible members includes tasks that missed the query. A direct match can
have zero visible members when no task filter applies.

Both the band query and the signed-in viewer's additional task query
apply the version rules before returning IDs. Global Task Search skips
superseded versions. For a task to contribute to Benchmark Search,
a current publication must pin its ID and digest. Scoped Task Search requires that
pin on the requested current publication. These pins can include
superseded versions. A Community grant alone supplies no canonical membership.

The [ranking and filter rules](../adrs/adr-0119-ranked-dual-tantivy-search.md#text-and-order)
apply before paging. A direct benchmark hit needs a qualifying member
when a task filter is selected. Each facet counts distinct results
per value across the qualifying members or tasks. Select a runtime
bucket by setting both inclusive bounds to its value in seconds.

The shared index contains public metrics from build time. Each page reads current
`public` metrics for visitors or `signed_in` metrics for account holders
in the authorization transaction. Task metrics require both ID and digest.
The `empirical_difficulty` filter and buckets use each qualifying task's
`difficulty_band`. An unknown band contributes no bucket and cannot match
a selected band. The `difficulty` axis uses the author's value independently.

Both runtime bounds and buckets use the task's `typical_runtime_sec`.
When the row or duration is missing, they use the same audience's live
`task_run_times` median. Without either measurement the task contributes
no runtime bucket and cannot match a bound. The task hit's `runtime`
retains the live timing and lineage. For tasks with a stored duration,
the service reads raw timings only for the returned task page.

## Ranked HTTP search

`GET /search/benchmarks` and `GET /search/tasks` use `OptionalUser`. A visitor
can search without credentials. An invalid credential returns 401. The API
passes the viewer to `query_search_v2` on each page and marks responses
`private, no-store`.

Both routes accept `q`, repeatable `app_slug`, `mcp`, `domain`, `capability`,
`difficulty` and `empirical_difficulty`, and inclusive `min_runtime_sec` and
`max_runtime_sec` bounds. A hit's `empirical_metrics` contains its
[stored summary](../adrs/adr-0120-public-task-score-adapters.md#snapshot-identity-and-search-metrics)
or null. A publication summary describes that publication, even when the
filters select a subset of its members.

On `/search/benchmarks`, a signed-in caller can set `omit_display_metrics=true`
to skip the publication summary lookup. Each hit then has `empirical_metrics: null`.
Visitors and callers using the default `false` keep the usual summaries.
This choice leaves task filters, facets, rank and cursor binding unchanged.

Task hits include `name`, `title`, `apps`, `mcps` and `declared_difficulty`
from the visible task version. One lookup per nonempty task page reads
the original name and title and resolves
`benchmark_id` and `benchmark_name` from current visible pins. Scoped
search uses the requested publication. Global search uses the lowest
dataset ID when several publications qualify. Both fields are null
without a current pin.

Use a benchmark hit's `dataset_id` with the same filters on Task Search to
inspect its matching versions. The page includes `items`, `total`, `facets`,
`revision` and `next_cursor`. The positive `limit` defaults to 50 and is
clamped to the API's configured maximum page size.

Set `GE_API_SEARCH_CURSOR_SIGNING_SECRET` to at least 32 random bytes.
If unset or empty, the API uses `GE_API_ZERO_SIGNING_SECRET` even when
Zero is off. It derives a cursor key with a search-specific HMAC-SHA256 label.
The service signs the next position, ordered result digest and a keyed
digest of the normalized request, viewer, revision binding and relevance
order. Pass `next_cursor` as `cursor` until it is null.

| HTTP status and detail.code | When it occurs | Client action |
|---|---|---|
| 400 `invalid_cursor` | Cursor signature fails verification | Discard the cursor |
| 409 `stale_cursor` | A signed cursor's binding or result order changed | Restart at the first page |
| 503 `search_unavailable` | No active reader or the selected secret is absent or shorter than 32 bytes | Retry later |

The web client in `web/src/data/search-v2-client.ts` sends both requests
through the same-origin API bridge and parses successful pages with Zod.
It sends each nonblank empirical difficulty selection as an
`empirical_difficulty` parameter. The parsed hits retain empirical summaries
on both routes and display fields on Task Search. The client forwards the
caller's abort signal and sends a nonblank `dataset_id` on Task Search.
It checks the HTTP status and structured `detail.code` together for cursor
errors and search unavailability.
A bridge 503 without that code is classified as `unknown`. The client exports
`SEARCH_V2_LIVE_SUBJECT` for consumers that subscribe to `search_v2`.

Shared URL state (`web/src/data/search-v2-url.ts`) and hooks
(`web/src/data/search-v2-hooks.ts`) back the `/benchmarks` Library UI
(`web/src/app/(app)/benchmarks/benchmarks-index.tsx`,
`benchmark-filters.tsx`). `shouldUseRankedBenchmarkSearch` keeps unfiltered
views and single-select `domain`/`capability` browsing on Zero (`useDatasets`
and `useDatasetFacets`) and routes nonempty `q`, multi-select `domain` or
`capability`, and advanced Search v2 filters (`app_slug`, `mcp`, `difficulty`,
`empirical_difficulty`, `min_runtime_sec`, `max_runtime_sec`) to
`useRankedBenchmarkSearch` (`GET /search/benchmarks`, `limit=50`, cursor
paging via `Load more benchmarks`). `useRankedSearchPages` subscribes to
`liveSubject.searchV2` via `useLiveSubjects` with no polling, resets to page 1
with a dismissible `cursorResetNotice` on `409 stale_cursor` or
`400 invalid_cursor` continuation errors (rearming after a new revision binding
or successful continuation page while preventing back-to-back same-revision loops),
retains `isUnavailable` while a `503 search_unavailable` refetch with no loaded
data is in flight (clearing on success, a different error, disable, or query
key change), participates in `BenchmarkSession` cancellation and cross-tab access
purges (`web/src/lib/benchmark-session.tsx`), and clears retained hits on
`accessFailure` (`401`/`403`/`404`). For signed-in viewers, `BenchmarksIndex` passes `omitDisplayMetrics: true` to
`useRankedBenchmarkSearch` only while a Zero client is connected and unrevoked
(omitting the flag for visitors or disconnected/revoked sessions, tagging each
cached page with `omittedDisplayMetrics` so returning to or disconnecting on an
omitted cached query refetches full `empirical_metrics` in place without resetting
loaded pages on Zero connect), and passes ranked hits through
`useZeroRankedBenchmarks` (`web/src/data/search-v2-zero.ts`) to display live
`signed_in` empirical metrics in server relevance order, waiting while `pending`,
omitting `withdrawn` publications without falling back to HTTP hits (hiding
speculative totals and keeping `Load more benchmarks` reachable while
`hasNextPage` is true), and falling back to HTTP hits for anonymous viewers or
when Zero is `unavailable`. Retained
facet options in `BenchmarksIndex` stay scoped per viewer and clear immediately
on any access failure (`401`/`403`/`404`) across both Browse and ranked reads. Ranked facet pickers preserve
same-axis controlled taxonomy options from `BUNDLED_TAXONOMY_REGISTRY` when
active selections narrow the response counts. Ranked cards hydrate O(1) from the
unfiltered Zero catalog map with a safe `dataset_id` fallback card during
replication lag, render `SearchMatchReasonBadge` and an optional
`Empirical: <band>` chip, and fall back on `503 search_unavailable` to legacy
`useDatasets`/`useDatasetFacets` with a `role="status"` banner and Retry when
no advanced filter is active (or a `role="alert"` banner with Retry and
`Clear advanced filters` when an advanced filter is active).

### Ranked paging and withdrawals

In the Library and Task Search, `RankedResults` measures the result area on
Load more. It reserves that height and keeps the button focusable while
Zero checks the expanded list. The pending view hides the cards.

`useRankedDisplay` records withdrawn publication IDs and task ID/digest pairs
against the first HTTP page of each viewer's search. Each complete Zero
answer replaces the exclusions with the loaded hits missing from that answer.
Restored hits return even if others are still missing. Pending and unavailable
reads leave the exclusions unchanged. On disconnect, the cached fallback
omits the excluded hits. When it drops hits, it hides the total
until the last page, then counts the survivors. Appending a page or
remounting a cached search keeps the exclusions. A successful refresh
replaces the first page even if the response has identical content.

### Task Search

The Tasks link opens `/benchmarks/tasks`. The page enables `useRankedTaskSearch`
with any filter, a benchmark ID or a query containing a Unicode letter or number.
A ranked Library card with a
positive matching-task count links to the same search scoped by `dataset_id`.
Choosing a benchmark on a global result sets that scope. Within a scope,
the benchmark link opens its detail page. Search all benchmarks removes the scope.

The task page and Library share URL updates and a keyword field. Back
cancels a pending edit during the 300 ms delay. Both offer App and Named MCP entries
before counts arrive. The task page also offers Domain, Capability and both
difficulty pickers. The Library keeps its taxonomy controls and puts the other
four pickers and runtime bounds under More filters. The shared bar shows
counts from the ranked response. Options without a count show just the label.
An empty bucket keeps the built-in choices for that axis. A populated bucket
replaces those choices unless the reader has selected a value on that axis.

Visitors see the HTTP hits. Signed-in results use
[`useZeroRankedTasks`](zero-display-sync.md#ranked-search-display), wait on
a pending display and use HTTP hits when the display is unavailable.
After a withdrawal, the page shows surviving rows and withholds the total
until the final page. Load more tasks remains available even if the loaded
pages have no survivors. The shared hook clears retained data on an access
failure. Search unavailability shows an alert with Retry.

## Current v1 index

Every catalog text search answers from one lookup in a Tantivy index, and Postgres reads only the
rows a page shows. Before this, one word made Postgres read the text of every task: a builder search
for "biology" took 620.9 s on 2026-11-09. `okf/research/catalog-search-bakeoff-2026-11-09.md` has the
designs measured and why this one won.

## What it holds

The index holds every task with `visibility = benchmark`, superseded ones included, and every
member of a live published Community benchmark (`task_access.public_member`), whose own row is
private (STA-91, 2026-11-29; RandomBench's 362 members that day). Such a member carries
`flag:community` instead of `flag:published` and the benchmark's facet under `<name> (Community)`,
and it adds nothing to `bench`. The Benchmarks page requires `flag:published`, so it counts no
member and `/datasets` still lists no Community benchmark; builder task searches take either flag.
Only a public task carries a dataset's membership, so a private dataset member a Community
benchmark holds is indexed for that benchmark alone. `CatalogIndex.page` sums counts by name,
because same-named Community benchmarks of different owners share one label, as on the SQL path.
The task list's lookup reads no flag, so it gets a member's ID from the index; its own `visible_to`
condition still applies, and that already admits a published member for every signed-in account.
Any other private task stays in Postgres: production has 1,055, from one contributor, and none is
a benchmark member, so only the task list can show one, and it matches them there.

An [owner-published fork](../adrs/adr-0065-private-forks.md) appears in
`GET /tasks` for signed-in readers. Its name and title match through
`tasks.search_text` just as they did for the owner. The read predicate
applies to indexed IDs and direct matches, including the total. Publishing
a version creates no benchmark membership or builder search entry.

A token is a whitespace-separated piece of the lowercased text, and a word from the query matches
when it lies inside a token. A word holds no whitespace, so inside a token is the same as inside the
text, with no special case for `c++`, `.net` or `&`. A word too long for one regex is split into
pieces that must each appear, so there is no length limit.

| Field | Text |
|---|---|
| `names` | Title and name. |
| `body` | Summary, domain, category, tags and taxonomy labels. |
| `meta` | Generated metadata values, with each line's name removed. |
| `bench` | Name, organization and description of the task's current dataset benchmarks. |

A `SearchScope` row names the fields a path reads, and a new path is one more row. Each word must be
found in at least one of them, and every word must be found.

| Path | Fields |
|---|---|
| Task list | `names` |
| Builder `search_tasks` | `names`, `body`, `meta` |
| Benchmarks page and its facets | `names`, `body`, `bench` |
| Builder `search_benchmarks` | all four |

Since 2026-12-09 (STA-469) the Benchmarks page does not read this index: its one search
reads the Library word sets below. `BENCHMARKS_PAGE` stays for `GET /datasets?search_tasks=true`
callers, and the builder's `search_tasks` keeps its separate `BUILDER_BENCHMARKS` scope.

Filters live in the index too, so a common word needs no 100,000-row join in Postgres. A raw `facet`
field holds taxonomy, benchmark and flag terms, and each `LIMIT_COLUMNS` row gets a numeric field. The
builder takes their values from the same SQL the unindexed path uses (`admitted_by_columns`,
`LIMIT_COLUMNS`, the legacy taxonomy rule). Facets and the task list pass the found IDs to their own
queries instead, and the benchmark list and `search_tasks` count from the result.

Files beside Tantivy's, memory-mapped and keyed by document number, hold task IDs, an order hash and
benchmark membership. A seed mixes the stored hash into one order across pages, so a page stays a
fair sample of its matches. This order differs from the md5 order an unindexed listing uses.

## Build

Catalog triggers on `tasks`, `task_metadata_documents`, `task_taxonomy_assignments`, the publication
and membership tables, `datasets` and `skill2env_task_origins` send `catalog_search_changed`. Beside
each notice they store the transaction's id in `catalog_search_changes`, one row however many rows the
transaction changed (migration `c4e81f6a27d9`). A change counts only when it can change what the index holds: a `tasks` row fires when
it is or was `benchmark`, and a row in a table that names a task fires when that task is `benchmark`
(one primary-key lookup per row). So a private task, a fork's labels or a move between private and
shared starts no build, which matters because production creates up to 269 private tasks a day. The
`tasks` trigger names the columns the builder reads, and
`test_every_column_the_index_reads_notifies` fails when that list falls behind.
Migration `e1c7a4b92d53` (2026-11-29) adds the published Community benchmarks. A `custom_benchmarks`
insert, delete, or update of `visibility`, `archived_at`, `deletion_started_at` or `name` fires when
the row is or was `public`. A `custom_benchmark_tasks` row fires when its benchmark is live and
public. A row naming a task, and an update of a non-public task's read columns, fire when that task
is a live published benchmark's member. A Community description is not indexed, so writing it
sends nothing. The second `tasks` trigger repeats the column list, and the same test holds both.
The builder reads `tasks.generated_origin` for generated-task admission. In D1 the
mark mirrors its origin row, and the retained origin-table trigger provides the notice,
for a published Community member as well. Only `guard_skill2env_task` sets the mark, beside
an origin-row write, so neither `tasks` trigger names it. Nothing approves a task yet, and an
approval would have to write the origin row for the index to hear it.

The API starts `CatalogSearchIndexWorkflow` with one ID per deployment and an `ask` signal, so there
is one builder however many replicas ask, and a stack sharing the Temporal namespace cannot join it. It waits 60 s so a burst shares one snapshot, then the
`catalog_search_build` activity reads one repeatable-read snapshot and writes the index on the worker.
An ask during a build causes exactly one more pass, and the run continues as new when Temporal
suggests it (`is_continue_as_new_suggested`, gated per pass by `catalog-search-suggested-hand-over/<n>`).

On 2026-11-09 the production catalog of 203,095 tasks built in 28.5 s into 54.3 MB.

`put_dir` stores the folder in the CAS, a row in `catalog_search_indexes` names it, and
`catalog_search_index_ready` announces it. The worker keeps the newest two versions' rows and deletes
older rows. Every version's file stays in the CAS, where the production worker's account has no delete
right under `sha256/`: about 3.6 GB a day at 67 builds of 52 to 55 MB (2026-12-22).
An empty catalog builds byte-identical files, so a repeated digest refreshes its row. Any other build
gets a new digest even for an unchanged catalog, because Tantivy names its segment files at random.

A build reads the stored change ids in its own snapshot and deletes those ids in the transaction that
announces the version. A change that commits after the snapshot keeps its row, so it is still owed. The
version row also stores `builder`, a digest from `index_builder` of what turns rows into an index: the
three queries with their values, the taxonomy, the source of `catalog_search.py`,
`catalog_search_build.py`, `publication_search.py` and `dataset_filters.py`, and the Tantivy and
Unicode releases. An edit to one of those files, a comment included, costs one build at the next start.

## Library word sets

[ADR-0026](../adrs/adr-0026-library-search-over-zero-word-sets.md) records why the Library
searches these sets. The same build writes, from the same snapshot, a word set for each current canonical
publication: the unique lowercased whitespace tokens of its `benchmark` members' `names`,
`body` and `meta` text (MCP server names included) and of its own name, organization and
description, sorted and packed into chunks of at most 256 bytes (`publication_search.CHUNK_BYTES`).
A token over 256 bytes is stored in windows of up to 200 code points with 99-code-point overlap.
The windows derive from `SEARCH_WORD_CHARACTERS`, the 100-code-point Library term width, and
hold at most 800 UTF-8 bytes of text per row. Community
benchmarks get none. The chunks live in `benchmark_search_chunks`, under one
`benchmark_search_documents` row per publication whose digest lets a build rewrite only
the sets that changed, in the transaction that announces the index version. A publication
no longer current loses its rows. The write locks the changed sets' publications
(`FOR KEY SHARE`) and skips one deleted since the snapshot, so a deletion cannot fail the
announce. `member_texts` streams the current members in one query ordered by publication ID.
It joins the same assignments grouped by task that `task_rows` uses for Tantivy.
The build groups the stream across fetches, keeping one benchmark's task text plus the active
fetch partition and the chunks of the sets that changed. A publication with no eligible members
still gets a word set from its own metadata. `test_member_texts_reads_only_columns_the_index_triggers_announce`
holds the read to the columns the triggers above name. The build logs
`search word sets: N benchmarks, B bytes, C changed`.

A Library term matches a chunk exactly when it lies inside one of the benchmark's tokens, even
when it crosses a window boundary (`test_chunks_bound_long_tokens_and_keep_matches_across_windows`).
Every term may appear anywhere in the benchmark. Zero publishes the chunks and
`datasets.searchWord` matches one word per query and rejects tokens containing a separator
(`zero-display-sync.md`). Python's `search_tokens` splits on whitespace and NUL for both
`word_set` and `split_words`. REST's `document_match` reads those chunks for a keyword without
`search_tasks`. The named Zero query also accepts longer terms and matches them within a single
stored chunk. On 2026-12-09 the ordinary packing size was chosen by timing that query's SQL on
zero-cache's SQLite build over synthetic sets: 12, 30 and 58 ms per word absent from
10, 30 and 60 MB, against 86, 252 and 497 ms
for one token per row, with at most 216 KB of chunks synced for a word every synthetic benchmark held.
Production's total was not yet measured.

On 2026-12-11, a single zqlite view with matching chunks preserved the per-word publication IDs
for three synthetic terms. Its results serialized to 6.51 MB of JSON when those terms matched,
compared with 29.9 KB for the separate publication views. The Library keeps the per-word views.

### Generated word rule

STA-938 pins the Python 3.13 behavior of `catalog_search.search_tokens` and `split_words`.
Lowercase the whole input without normalization or case folding. Split on Python whitespace
and NUL, keeping punctuation and U+FEFF. U+0085 and U+001C through U+001F separate words.
Cut each query token into consecutive pieces of 100 code points after lowering, then keep
the first occurrence of each piece. An empty result adds no keyword filter.

Run `uv run python scripts/generate_search_words.py` from the repository root to regenerate
`services/zero/src/search-words.generated.ts` and `scripts/search-words.generated.json`.
The TypeScript exports `pinnedLower`, `isSearchSeparator` and `isAlphanumeric` for one character,
and `splitSearchWords`.
Its `lookup` binary search takes its midpoint as `(left + right) >>> 1`, not `/ 2`, so
`scripts/zero_runtime_inputs.py` strips the generated TypeScript instead of falling back to raw
bytes (2026-12-16, FIX-STRIP-938).
Migration `20261216_library_search_metadata.py` (`8e0d251960a9`) copies the JSON numbers
into its own `search_lower_v1(text)`, an immutable SQL function, so a later regeneration
cannot change it. `test_library_search_metadata_migration.py` checks the copy. ASCII input
uses `translate` over A-Z. Other input first turns each final capital sigma, read from the
original text, into U+03C2, then expands U+0130 and translates the 1,432 one-to-one mappings.
Its classes are code point ranges, so the collation does not change them. On 2026-12-16,
on PostgreSQL 18.7 under en_US.UTF-8 and C, it matched Python 3.13.12 on every non-NUL
scalar alone and in four sigma contexts (5,560,315 strings). It also matched on 300,016
mixed strings.
A 600-character mixed description took 2.3 ms and 1 MiB of non-ASCII text 1.2-1.8 s.
`datasets.search_text` stores this function's result for name, organization and description,
which `GET /datasets` reads (`dataset_filters._metadata_holds`). The Library page and
`datasets.searchWord` import the TypeScript rule from `services/zero/src/search-words.ts`
(STA-938-B). Generating the files leaves the stored chunks unchanged.
Canonical member rows store `search_lower_v1(concat_ws(' ', name, title))` in
`canonical_dataset_task_members.search_text`, set by a row trigger (migration
`20261216_member_search_text.py`, `1b6d2fb52966`). The revision creates the function and trigger
with `OR REPLACE`: opening its backfill's autocommit block commits them, so a migrate run that
replays the revision after a failed backfill replaces both, keeping `CREATE TRIGGER`'s
`SHARE ROW EXCLUSIVE` lock, and resumes the backfill, which skips rows already fixed.
`canonicalBenchmarks.tasks` and `taskCount` need each query piece as a literal case-sensitive
substring of that string (STA-938-C). On 2026-12-16, on 350,000 synthetic rows, the function took 2.0 s against 0.11 s for `lower`, and
the revision's backfill fixed 10,674 rows in 11.3 s.

`GET /tasks` accepts a catalog index hit or a non-benchmark task containing every query piece
in `tasks.search_text` (STA-938-D). Both the count and page still enforce viewer access and
version filters. Each piece is a literal case-sensitive substring, including `%`, `_` and
backslash. The old PostgreSQL `ILIKE` could disagree with Python 3.13 on final sigma, İ
and U+A7CE/U+A7CF on PostgreSQL 18.7 with libc `en_US.UTF-8`.

Migration `3df9c1a670b2` installs a BEFORE INSERT OR UPDATE OF name, title, search_text
trigger that stores `search_lower_v1(concat_ws(' ', name, title))`. It commits the column
and trigger before grouping existing task IDs by organization and UTC creation date.
Each group updates only differing rows and commits independently. A restart replaces
the trigger and resumes without rewriting matching rows. The column stays out of
ordinary ORM reads, API responses and Zero. On a PostgreSQL 18.7 scratch copy the upgrade
took 78.8 s for 350,010 synthetic tasks. The largest groups each updated 86,400 rows in
14.3–23.6 s. Concurrent writes to those rows can wait for the group to commit.

The earlier experiment evaluating `search_lower_v1` on each row during the read
measured 14 to 17 times slower: the count statement's median of three warm runs, 2026-12-16,
PostgreSQL 18.7, 350,003 synthetic non-benchmark tasks with 3 % non-ASCII titles that each hold
Σ. Production's collation and non-ASCII share were not checked.

| Viewer, query | `ILIKE` (ms) | `search_lower_v1` (ms) |
|---|---|---|
| contributor, `parser` | 365.9 | 5,637.1 |
| contributor, `fix parser module` | 398.4 | 6,801.6 |
| admin, `parser` | 131.1 | 1,883.1 |
| admin, `fix parser module` | 143.5 | 2,273.8 |

`CatalogIndexWriter.add` gives the whitespace
tokenizer `search_tokens` joined by spaces, so NUL, U+0085 and U+001C through U+001F separate
index tokens as they separate query words; the next full build writes them.

All range endpoints are inclusive decimal Unicode code points. Each range table is sorted
by its first endpoint and has no overlaps.

| JSON field | Meaning |
|---|---|
| `unicodeVersion` | Python's Unicode database version, `15.1.0`. |
| `width` | Query piece width from `SEARCH_WORD_CHARACTERS`. |
| `separators` | Each `[first,last]` separates tokens. |
| `lower` | For each `[first,last,delta]`, add `delta` to the input code point. |
| `expansions` | Replace the first code point of each row with all remaining code points in order. U+0130 becomes U+0069 U+0307. |
| `ignorable` | Skip each `[first,last]` when looking for neighbors of capital sigma. |
| `cased` | Each `[first,last]` counts as cased after skipping ignorable neighbors. |
| `alphanumeric` | Each `[first,last]` is a letter or number to Python's `str.isalnum`. Only the packed Zero search words use it. |

For U+03A3, look in both directions in the original input. Use final sigma (U+03C2)
when the nearest non-ignored predecessor is cased and the next non-ignored character
is absent or uncased. Otherwise use the ordinary lowercase mapping. Code points with
no mapping remain unchanged. Python and Vitest share `web/src/data/__fixtures__/search-words.json`.

## Serving

Each API process extracts the newest version under `data_dir/catalog-search/` (the container's
tmpfs), opens it and swaps one reference. A search in flight finishes on the files it holds, and a
failed download keeps the old version serving. Before LISTEN starts, the API removes any copy an
earlier process left there (a laptop's `.ge-data` outlives each `--reload`), and its start awaits one load.

A notice can be lost only while LISTEN reconnects or while no API is up, so each API start and each
listener reconnect re-read the newest version and check whether a build is owed (`build_owed`). It is
owed when `catalog_search_changes` holds a row, when no version is stored, or when the newest version's
`builder` is NULL or is not this code's. A start with nothing owed asks for no build
([ADR-0118](../adrs/adr-0118-catalog-index-builds-only-when-owed.md)). LISTEN starts before the first
check, so a change that commits after the check still sends its notice. A notice asks without checking.
No timer runs, and a failed check or ask retries with failure-only backoff.

Each build is one attempt, and the workflow runs a failed one again until it lands. Before the
rerun it waits 30 s, doubled for each further failure in a row, and an ask ends that wait early. It
then waits a 2 min gap (instead of 60 s), which an ask does not shorten. Not counting build time, a
build that always fails runs 7 times in the first hour with no ask, and ever less often after that.
With an ask during every build it runs 30 times an hour. A landed build resets the failure count,
and continue-as-new carries it. A build cut by a worker restart counts as a failure. Cancelling the
workflow still ends it.

The wait has no limit, and a failure counts even when an ask ended its wait. After many failures
with asks, the next failure with no ask can leave the build waiting days or longer, until the next
catalog change, hand-sent notice, or API start or listener reconnect that finds a build owed.

With no usable index, a search answers 503 and there is no fallback to a database scan.

## Rebuild by hand

Send the same notice the triggers send, from any connection to the application database:

```sql
NOTIFY catalog_search_changed;
```

An API process must be listening, because a notice sent by hand stores no change id for a later start
to find. The build starts within about a minute, or about 2 min when the last build failed; a build already
running finishes first. Send the notice after fixing whatever made builds fail, because the next
rerun may be far off. `SELECT digest, task_count, built_at FROM catalog_search_indexes ORDER BY
built_at DESC` shows the versions.

## Rules users see

These apply to every builder chat on every harness, the benchmarks page and the task list.

- Several words find tasks holding all of them, in any order, and each may match inside a longer word.
- On the Benchmarks page several words find benchmarks holding all of them anywhere in their own
  text or their tasks' text, generated metadata included; a new task text is found after the next build.
  Right after the migration that adds the word sets, until the first build commits (about 60 s
  plus a build, 28.5 s on 2026-11-09), a search finds benchmarks only by name, organization and description.
- A task imported into the public catalog appears shortly after the import finishes. No time is
  promised, and counts may lag until the next version is swapped in.
- A published Community benchmark's members appear in builder searches shortly after it is
  published and drop out once it is unpublished, archived or being deleted. They never count on the
  Benchmarks page.
- A container with no usable index answers that search is unavailable.

## Search v2 projection registry

`services/api/src/ge_api/services/search_v2_projection.py` implements the shared Phase 1
typed field-projection and query-normalization layer specified by ADR-0119 while keeping
the v1 index and word-set builder untouched.

- **Shared normalization:** `tokenize_search_text`, `normalize_search_text`, and
  `parse_search_query` lowercase and split alphanumeric runs on whitespace, underscores,
  punctuation, and NUL so index projection and query parsing stay aligned.
  `extract_benchmark_basename` strips the organization prefix for exact and prefix
  precedence, and `resolve_subject_taxonomy_terms` derives controlled subject phrases
  directly from `TAXONOMY_REGISTRY`.
- **Typed records and registry:** `SEARCH_V2_FIELD_REGISTRY` declares the fields of
  `BenchmarkSearchDoc`, `TaskSearchDoc` (keyed by `(task_id, digest)`), and
  `BenchmarkMembershipEdge` (`(dataset_id, task_id, digest)`). Exact `apps`
  (`tasks.app_slugs` with recorded provenance) stay separate from inferred `software`,
  named `mcps` (`$.mcp.servers[*].name`) stay separate from `declared_mcp_server_count`,
  supplied `summary` stays separate from `generated_summary`, active controlled taxonomy
  consults legacy columns only on unassigned axes, `observed_runtime_seconds` from
  `task_run_times` keeps unknown runtimes as `None` separate from
  `declared_agent_timeout_sec`, and persisted `empirical_*` metrics from
  `task_search_metrics` and `benchmark_search_metrics` (`FieldProvenance.OBSERVED`)
  stay separate from supplied `tasks.difficulty` and `declared_agent_timeout_sec`
  with missing rows remaining `None`.
- **Read-only snapshot loaders:** `current_benchmark_snapshot_query` (omitting
  `signed_in_scored_run_count` as `NULL` when `principal is None`),
  `current_membership_snapshot_query`, `task_snapshot_query`,
  `empirical_metric_audience` (`"public"` for `principal is None`, `"signed_in"`
  otherwise), `load_benchmark_search_metrics_for_audience` and
  `load_task_search_metrics_for_audience` (chunked `uuid_array` primary-key
  lookups of at most 5,000 IDs pinning exact `(task_id, digest)` pairs and
  validating storage invariants),
  `read_search_v2_snapshot` (pure caller-session read that pins membership reads to the
  loaded benchmark IDs, scopes `task_run_times` via `run_visibility.audience_keys(None)`
  for anonymous snapshots or `account_run_keys()` for signed-in snapshots, loads
  empirical metrics for `empirical_metric_audience(principal)`, and projects
  rows off the event loop via `shielded_thread`),
  `read_search_v2_build_snapshot` (sharing `build_benchmark_snapshot_query` and
  `build_task_snapshot_query` with `publish_search_v2_index`, hardcoded to
  `principal=None` and `metric_audience="public"` with `include_run_times=False`), and
  `load_search_v2_snapshot` (opening a fresh
  `REPEATABLE READ READ ONLY` transaction from an `async_sessionmaker`) reuse
  `dataset_filters.current_publication_ids`, `dataset_filters.member_task_join`
  (retaining pinned superseded versions), `task_access.visible_to`,
  `task_access.public_member`, `task_access.returned_fork`, and `task_run_times`.

## Packed rows for ranking over Zero

`zero_search_codec.py` builds one benchmark's search rows and `web/src/data/zero-search-codec.ts`
provides the browser ranker (STA-1347). The writer runs before the reader rollout.
Both languages test against
`web/src/data/__fixtures__/zero-search-golden.json`: Python must produce its rows, and
TypeScript must rank those rows into its expected results.

- **Words:** lowercase runs of letters and numbers, without repeats. Text with none has no
  words. The browser uses the generated `alphanumeric` table because Node 24 (Unicode 17)
  counts 9,039 characters as letters or numbers that Python 3.13 (Unicode 15.1) does not.
- **Packed lists:** ascending ordinals stored as base-128 gaps, low bits first, then base64.
  In `hits`, a score byte from 1 to 255 follows each gap. An empty list is an empty string.
- **Scores:** a word's score adds `boost * 2.2 * tf / (tf + 1.2)` over the registry's text
  fields and scales the sum so the highest possible total is 255. It uses nothing from other
  benchmarks, so each can be rebuilt alone. `content_digest` changes only when a row does.
- **Facets:** `[value, task count, packed ordinals]` for each value on `app`, `mcp`, `domain`,
  `capability`, `difficulty`, `band`, `runtime`, `superseded` and `shared`. An axis with no
  values has no row. Runtime values are exact seconds, the empirical time first and then the
  observed one. A `shared` value is `task_id:digest`, for a task the caller says is in two or
  more current benchmarks.
- **Keyed tasks:** `keyed_task_row` is for a task outside every current benchmark. Its
  `search_text` holds `word:score` pairs, so it ranks with the same scores.

`matchZeroSearch` requires every word and every filtered axis on the same task, and weights
each word by how rare it is among the tasks in scope. Without a benchmark scope, a task search
adds keyed tasks, drops superseded ones of both kinds, and keeps one copy of a `shared` task:
the highest score, then the lowest benchmark ID. It compares only benchmarks in the rows it was
given, so a reader who cannot see one benchmark still gets the other's copy. Benchmark and
scoped searches keep superseded pins and every benchmark's own copy. `rankTasks` sorts by
score, and `rankBenchmarks` follows ADR-0119's order.

Results can differ from Search v2:

- A word matches only as a whole word, except at the start of a benchmark's name.
- Field length does not change a score, and a phrase in a title earns no bonus.
- Rarity counts every task in scope, a shared one once per benchmark. Search v2 counts only the
  tasks that matched.
- A query does not match a taxonomy subject by itself, though its label is searchable text.
- Facet counts leave out run times.

### Standalone ranked search hooks

The hooks in `zero-ranked-search.ts` use the signed-in Zero client and request
zero retention for their views. They rank the hits, then load cards for the
first 50 and the first hit of the next page. Each additional page expands
that window by 50. While a page loads, the hooks keep the last completed
window live and ignore further page requests, even after the loading deadline.
Retry reopens unanswered views. A task scope without words or filters uses ordinals from
the canonical member pages and the facet mapping in `zero-search-codec.ts`.
The hooks hide missing cards and clear results on disconnect. Both pages
still use `search-v2-hooks.ts` pending the cutover.
