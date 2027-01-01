---
type: adr
title: "ADR-0119: Rank Benchmark and Task search with two Tantivy indexes"
description: "Amend the ranked Tantivy decision to prepare search projections in a short-lived job and serve ranked search through normal Zero reads."
tags: [adr, search, catalog, zero]
timestamp: "2026-12-29"
status: stable
supersedes:
  - "okf/adrs/adr-0026-library-search-over-zero-word-sets.md"
related:
  - "okf/architectures/catalog-search-index.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/architectures/live-events.md"
  - "okf/architectures/task-metadata-documents.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/runbooks/main-vm.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1347"
  - "https://linear.app/standard-environments/issue/STA-1350"
---

# ADR-0119: Rank Benchmark and Task search with two Tantivy indexes

## Amendment on 2026-12-31

For [STA-1347](https://linear.app/standard-environments/issue/STA-1347), replace
query-time Tantivy on the main VM with whole-word ranked search over normal Zero
WebSockets. The existing short-lived Cloud Run job precomputes publication words
and facets and a keyed projection for tasks outside current publications.
The API leaves the legacy pair unloaded during the transition. The [ranked pages](../architectures/catalog-search-index.md#ranked-search-over-zero)
use Zero for search and display name, benchmark, task or filter match badges.
Fill the tables in the first release and add them to Zero in the second release.
Edits to tasks outside current publications, and late changes to runs that signed-in
users can read, leave a durable mark that requests a build. A private run on a task
outside current publications leaves none.
When a pinned task stops being readable by every signed-in account, the same
transaction deletes the packed rows of each benchmark that pins it. Those benchmarks
return to ranked search at the next build.
The sections below record the earlier Phase 1 design.

## Decision and scope

Adopt candidate C, two self-hosted positional Tantivy indexes behind one ranked
API, for [STA-1347](https://linear.app/standard-environments/issue/STA-1347).
This is the Phase 1 implementation contract. The
[catalog search note](../architectures/catalog-search-index.md) describes the current system.

This decision partially supersedes the [Library decision in ADR-0026](adr-0026-library-search-over-zero-word-sets.md).
Move every nonempty keyword query, including long queries, and every advanced
filter to ranked search. Use the same API for granular Task Search. Retire
the word-count routing split and cross-task keyword matching on those paths.
Keep Zero for live Library browsing, including the simple taxonomy-only reads
it can answer, with the existing browse fallback. Preserve the builder, legacy
API clients and their word rules during rollout.

PostgreSQL remains authoritative for catalog records, membership, permissions
and revisions. The search files are disposable derivatives. Add no hosted
search service or vector store.

## Why this design

A benchmark word set loses the identity of the task that supplied each word.
It cannot say how many tasks met a request or whether the task mentioning an
app also used a particular MCP server. Popularity can put an incidental mention
ahead of a benchmark devoted to the subject.

The [Phase 0 A baseline](https://linear.app/standard-environments/issue/STA-1347#comment-dd1e7d78-d6eb-4de8-9f45-86e948fab233)
and [B/C/D comparison](https://linear.app/standard-environments/issue/STA-1347#comment-81ca6a9c-1ce6-4254-8af0-6dd42544583f)
used frozen suite `f71d1a91` on 29 December 2026. It covered 153 general
benchmarks and 79,424 tasks. Of 120 intents, 110 had positive judgments,
nine expected no matches and one lacked an eligible target. The table scores
the same 98 positive intents supported by all four systems. nDCG@10 measures
graded relevance in the first ten results. The grades came from catalog fields
and lack independent human review.

| System | nDCG@10 | Exact benchmark first | Local warm p95 |
|---|---:|---:|---:|
| A · Live Dev | 0.59464 | 10/16 | Unmeasured |
| B · Title-first control | 0.74717 | 16/16 | 10.78 ms |
| C · Ranked dual-index Tantivy | 0.98465 | 16/16 | 14.56 ms |
| D · PostgreSQL 18 full-text search with `pg_trgm` | 0.98661 | 16/16 | 29.65 ms |

Timings cover three warm passes over all 120 intents after one initial pass,
one query at a time, including grouping, exact counts, facets and sorting.
Live Dev list timings included network time and excluded separate facet
requests. The local measurements cannot predict API latency.

B was fastest but left just one benchmark in the first ten for `finance`
with at least half its members matching. C and D each put eight there.
D scored slightly higher overall. C recovered the same result sets with a
lower warm p95 and occupied 14.79 MiB locally against D's 104.74 MiB of
tables and indexes. C and D shared the benchmark ordering rule, so the
experiment does not isolate the effect of BM25.

In a separate synthetic control, C put the normalized title for `terminal bench`
first and excluded a popular benchmark with one word on each of two tasks.
The live canonical rank remains unverified. Exact matches set precedence.
Five exact queries also found 17 lower-ranked benchmarks in total beyond
the target-only judgments. Keep real secondary matches in the counts.

## What a result means

### Records and access

Project the fields once for both surfaces. Give each current canonical
publication a Benchmark record with its ID, name, organization, description
and release provenance. Give each task version a Task record keyed by
`(task_id, digest)`. Keep publication membership edges keyed by `dataset_id`
and the exact task version. Use `dataset_filters.current_publication_ids` for
current publications and `member_task_join` for version identity. A scoped
task search must honor a publication's pinned version even if superseded.
Keep the global task list's default exclusion of superseded versions.

Apply the requested scope and current PostgreSQL access rules **before**
scoring, grouping, counting or producing explanations. Use
`task_access.visible_to` for the viewer and preserve the distinction between
anonymous and signed-in access. Only eligible members of current canonical
publications may contribute to Library matches. Community publication alone
confers no canonical membership. Preserve the [Community and private task
boundaries](../architectures/catalog-search-index.md#what-it-holds).
Keep private-only data out of the shared catalog projection. A task read grant
must not imply permission to run the task. Excluded rows must contribute
neither to result totals nor to the denominator of a matching share.

### Text and order

Keep positions and field identity for names and titles, keywords, tags, apps,
named MCP servers, software, taxonomy and summaries. Preserve the distinction
between supplied and generated text. Use the same lowercase and separator
rules for projection and queries. Split alphanumeric words at punctuation,
underscores and whitespace so `google sheets` and `GOOGLE_SHEETS` agree.
Keep structured keys separate from searchable words. Include mentions
embedded in identifiers in broad keyword searches.

Require the words on one record, allowing evidence across its fields.
A controlled subject can also match its corresponding taxonomy assignment.
With no member filter, a benchmark may match directly even with zero
matching tasks. With a member filter, require one visible task to meet
the text and every selected axis together. A word on the parent or another
task cannot satisfy part of that request. Apply the same rule to the
matching-task count and the Task Search opened from it.

Open Task Search at `/benchmarks/tasks`. Carry the Library query and filters
into a matching-task link and scope it to that publication. Start a global
task search when the reader supplies a filter or a keyword containing a letter or number.

Rank benchmarks by the strongest eligible evidence, in this order.

1. Exact normalized title or basename, ignoring the organization prefix.
2. A normalized title prefix.
3. Coverage of the query words in the title.
4. Other direct benchmark evidence.
5. Matches in member tasks alone.

Within a tier, order by direct score, the fraction of visible members
matching, then the best matching task score, descending. Break ties by
stable ID. Rank tasks by field-weighted BM25 with a title phrase boost,
then stable ID. Keep the reason for each hit so the viewer can distinguish
a title match from a task match.

### Filters and exact counts

Offer the same selections on both surfaces. Match any selected value within
an axis and intersect axes on the same task. Use the same controlled taxonomy
keys and legacy mapping as `dataset_filters.taxonomy_match`.

| Selection | Evidence |
|---|---|
| App | Exact `tasks.app_slugs` values. Preserve their source. Inferred software can match text but cannot create an App value. |
| Named MCP | Server names at `$.mcp.servers[*].name` in the matching version's `task_metadata_documents.document`. A declared count or app slug cannot supply a name. |
| Domain and capability | Controlled assignments for the active taxonomy version. Consult the legacy column only on an axis with no assignment. |
| Difficulty | Declared task difficulty, separate from empirical model scores. |
| Runtime | Inclusive bounds on measured median seconds. Preserve lineage and timing kind from `task_run_times`. Keep declared timeout separate and respect the run audience. |

Missing evidence stays unknown. A missing duration cannot match a numeric
bound, and a missing server list cannot establish that a task uses no MCP.
The runtime experiment covered ten measured agent medians from one benchmark.

Return the ranked page, match reasons, exact total, per-benchmark matching
task counts where applicable, facet counts and revision together from
`/search/benchmarks` or `/search/tasks`. Count over the full authorized
match set before pagination. Count a distinct publication once per value on
Benchmark Search and a distinct task once per value on Task Search. Derive
buckets from qualifying members. A direct-only benchmark adds no task hits.
Adding a filter on a new axis must reproduce its bucket count at the same
revision and viewer scope.

For example, C returned the following results for `slack` on the frozen data.

| Selection with the keyword | Benchmarks | Tasks found / expected |
|---|---:|---:|
| No filter | 13 | 473/473 |
| App `slack` | 3 | 230/230 |
| Named MCP `slack` | 1 | 6/6 |
| Both on one member | 0 | 0 found, 0 expected |

Twelve publications supplied the 473 tasks. One more matched directly.
The joint selection found no recorded intersection. Live Dev found 18 of
473 tasks with the keyword and zero of 230 when also filtering by App.

## Publication, refresh and paging

Build both indexes, membership edges and facet columns from one consistent
read-only PostgreSQL snapshot. Record the content revision and format in a
versioned manifest. Store the complete generation as one content-addressed
artifact in the shared CAS. Publish its digest and announce it after storage
succeeds. Keep v1 available for existing consumers.

Isolate the build from the control worker in a one-shot Cloud Run job
after the worker stall on 2026-12-29. Provision the job and release its
image separately from enabling automatic builds
([STA-1347](https://linear.app/standard-environments/issue/STA-1347)).
Keep builds off by default. Give Temporal one launch attempt per pass
and retain the execution name so a replacement worker can resume waiting.
Require both successful execution and a compatible publication covering
the requested generation. An audit event prompts a read of the execution.

Open and check the compatible pair before swapping one reader reference.
A failed load must never expose half a generation or replace a newer one
with an older one. Retain the previous pair for in-flight readers subject
to current permissions. If no usable pair exists, report search unavailable.

Advance durable content revisions on changes to projected inputs or
membership. Advance access revisions on grants, revocations and visibility
changes. Recheck authorization on every request, including continuation
pages. A revocation must take effect without waiting for an index rebuild.
Store normalized task text alongside facets in the shared index. Use it
for scoring only when the live content generation and task digest match
the index. Reproject shared candidates during a rebuild and keep
viewer-only evidence in the request snapshot. Narrow empirical searches
by live audience bands before extracting task documents.
Apply the same version scope to band and viewer-only candidate discovery
as to final authorization. Let signed-in clients that read publication
summaries through Zero omit the API summary lookup. Keep this display
choice out of the search cursor.

Bind cursors to the search, viewer scope, content generation, access revision
and stable order. Restart paging when the binding changes.

Read observed run times in the viewer’s request snapshot on both search
surfaces. Keep public empirical metrics and both publication counts in the
shared pair. Raw job, trial and timing changes invalidate live reads through
the access revision. A private run therefore cannot request a shared build
through those triggers. A change to a projected count or public metric
requests a build through its own table.

Use [live events](../architectures/live-events.md) to request builds on
committed changes and reload on publication. Subscribe before reading
current revisions at startup and resynchronize on reconnect. Invalidate
results on generation or access events. Discard revoked data and refresh
cards or task rows and facets together. Do not poll.

## Rollout and reconsideration

Use release dates with provenance from [STA-1350](https://linear.app/standard-environments/issue/STA-1350).
STA-1350-P1 owns the provenance columns, backfill for 32 benchmarks with
missing dates and the separate 4.1.0 date correction. Keep unknown dates
unknown and distinguish fallback sources from upstream release dates.

The Phase 0 projection scales publication bytes from 153 to 418 publications
and other bytes from 79,424 to 318,571 tasks. C projects to 59.22 MiB on
disk. Two unpacked generations plus one staged archive at the measured
0.8325 compression ratio project to 167.74 MiB. Including a simultaneous
legacy swap at the same ratio gives about 397.82 MiB against the original
512 MiB API tmpfs. The 410,510-task snapshot on 2026-12-31 exceeded that
budget on its first load. The [main VM runbook](../runbooks/main-vm.md#host-state-none-2026-10-05)
records the revised allocation and the cost of overlapping API containers.

Before rollout, measure peak scratch during a real post-backfill swap with
legacy files, staged archives and readers still holding old generations.
Measure end-to-end latency under concurrent load including broad filters
and exact facets. Verify refresh time, reconnect recovery and revocation
during paging across viewer roles. Repeat the relevance and count checks
through the API and both interfaces. Revisit candidate D if the swap does
not fit, freshness cannot be maintained or concurrent load invalidates
the latency advantage.
