---
type: adr
title: "ADR-0056: One stored benchmark answer for ordinary readers, replaced by whole families"
description: "A custom benchmark's ordinary readers share one answer built with no account from the benchmark's grant or publication context; each task family where it differs from the owner's stored rows is replaced whole, with no rows when the readers hold none. The owner keeps its own build and the campaign comparison stays publication-only."
resource: "services/api/src/ge_api/services/benchmark_reader_totals.py"
tags: [adr, leaderboard, custom-benchmarks, permissions]
status: stable
timestamp: "2026-12-17"
sources:
  - "services/api/migrations/versions/20261230_reader_page_grants.py"
  - "services/api/src/ge_api/services/benchmark_reader_totals.py"
  - "services/api/src/ge_api/services/leaderboard_groups.py"
  - "services/api/src/ge_api/services/leaderboard_totals.py"
  - "services/api/src/ge_api/db/tables/leaderboard_totals.py"
  - "services/api/migrations/versions/20261216_leaderboard_totals_audiences.py"
  - "services/api/src/ge_api/services/benchmark_deletion.py"
  - "services/api/src/ge_api/services/benchmark_access.py"
  - "services/api/src/ge_api/services/task_access.py"
  - "services/api/tests/test_benchmark_reader_totals.py"
  - "services/api/src/ge_api/services/reader_changes.py"
  - "services/api/migrations/versions/20261216_reader_change_asks.py"
  - "services/api/migrations/versions/20261217_reader_model_pages.py"
  - "services/api/migrations/versions/20261217_reader_group_pages.py"
  - "services/api/src/ge_api/services/reader_group_pages.py"
  - "services/api/tests/test_reader_group_pages.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/services/leaderboard_model_groups.py"
  - "services/api/migrations/versions/20261217_totals_writer_version_index.py"
  - "services/api/tests/test_reader_changes.py"
  - "services/api/src/ge_api/services/ordinary_reader.py"
  - "services/api/tests/test_ordinary_reader.py"
related:
  - "okf/architectures/analyze-board.md"
  - "okf/adrs/adr-0049-leaderboard-first-read.md"
links:
  - "https://linear.app/standard-environments/issue/STA-878"
  - "https://linear.app/standard-environments/issue/STA-879"
  - "https://linear.app/standard-environments/issue/STA-363"
---

# ADR-0056: One stored benchmark answer for ordinary readers, replaced by whole families

A custom benchmark's stored pages and leaderboard totals are built as its owner sees them. Any
other reader reads live, logged `leaderboard_live_read reason=viewer`, because their evidence
can be narrower than the owner's ([analyze board](../architectures/analyze-board.md)).
[STA-363](https://linear.app/standard-environments/issue/STA-363) asks for stored answers for
those readers, and [STA-878](https://linear.app/standard-environments/issue/STA-878) is its
first step. The team's RES-LEADERBOARD research verdict (2026-12-16) set the design; this
record holds the parts later PRs build on.

## Decision

1. **The owner keeps its own build.** Its totals rows stay `creator = ''` and its pages stay
   as they are. For a live published benchmark, STA-1036..1039 switches `private_group_scope`
   (which `owner_scope` uses) to the signed-in stranger's scope (`shared_group(None)` plus
   anchored non-direct trial lineage checks), so `creator = ''` and `audience:ordinary` match
   on live published benchmarks while private shared benchmarks keep their separate owner build.
2. **Ordinary readers share one answer, built with no account.** An ordinary reader holds a
   current grant to the benchmark or, for a published benchmark, is any signed-in account.
   `leaderboard_groups.reader_group_scope` passes the benchmark to
   `shared_group(None, group, benchmark_id=B)` at every group join and to
   `task_access.visible_to(None, benchmark_id=B)` for newer task versions, and keeps
   `trial_evidence_allowed(None)`. It excludes owner-only groups, groups that ran
   a draft and groups with a generated task still awaiting security approval.
   Deleting a draft sets `run_groups.owner_only` in the transaction that removes
   the revision pins. Even the group's committed trials stay out of the shared answer.
   Of newer task versions it reads those that are public or, on an
   unpublished benchmark, its own members with an approved origin. Building this answer
   grants no access. A read still needs the reader's own current grant or publication. The
   campaign comparison keeps `shared_group_scope`, which opens a published benchmark's
   groups only. A grant covers the revision metadata of those committed groups alone: on
   the stored readers' page and on every live page a reader gets, the legacy page lists a
   snapshot that a run group references or that names comparison sources only through a
   group that reader counts (2026-12-17).
3. **A differing family is replaced whole.** The readers' totals are compared with the
   owner's stored rows per task family (`task_key`), over the families a caller names and
   every family either side holds (`benchmark_reader_totals.family_replacement`). Every
   column except `owner_kind`, `owner_id`, `creator` and `writer_version` is compared with
   each value's type: pool, configuration, judges, roots, executions, slot tasks, scores,
   times, order and multiplicity. A family that differs in any row, in either direction, is
   replaced whole. All the owner's rows for that key are left out and the readers' rows are
   used instead, which is no rows when the readers hold none. An equal family keeps the
   owner's rows. A tie that keeps another root differs even when the totals agree.
4. **The comparison base is the owner's stored rows**, the rows a fold reads, so an equal
   family reuses exactly what it was compared with. `reader_replacement` runs after the
   owner's families are rewritten, in the same transaction.
5. **The readers' rows are labelled `creator = 'audience:ordinary'`** under
   `owner_kind = 'benchmark'` (`ORDINARY_AUDIENCE`). A creator's user id is stored only under
   `owner_kind = 'dataset'`, so the label cannot collide with one, and it grants no access. A benchmark fold will not use the dataset creator rule in
   `folded_evidence`, which keeps the base family whenever no replacement row exists.
6. **Delivery order.** STA-878a builds and compares, and stores nothing. STA-878b stores the
   replacements with a manifest per benchmark and audience (decisions 7 and 8), so an empty
   replacement and a missing one differ. STA-878c routes the remaining changes that make them
   stale, such as pending score rows and asks. STA-879 to STA-882 serve them on GETs and Zero
   and add personal answers. STA-363 closes when no custom benchmark GET scores live.
7. **Stored with a manifest, covered only on the owner's current generation (STA-878b).**
   `leaderboard_totals_audiences` has one row per benchmark and audience. Audience `''` holds
   the owner's generation. Statement triggers on `leaderboard_task_totals` add 1 to it for each
   INSERT, UPDATE or DELETE that touches the benchmark's `creator = ''` rows, so an older pod's
   or a rollback's owner write counts too, and a TRUNCATE deletes every audience row. The
   `audience:ordinary` row is the manifest: its own generation, the owner generation it was
   built on, the families compared, the replaced keys with their row counts, and its writer
   version (`READER_WRITER_VERSION`, 1; 2 since decision 9). `covered` holds only when all of these are true: the
   manifest is at that writer version or newer; it was built on the owner's current generation
   (a missing owner row counts as 0); no owner row is below `WRITER_VERSION`; and each replaced
   key's nonzero row count matches its stored reader rows. The drain's `store_task_totals`
   reads each benchmark holder's state before its owner rows move, then writes the readers
   after them. The write is whole when the owner was rewritten whole, or when the readers were
   uncovered and the owner was rewritten. It covers only the drain's families when the readers
   were covered. A holder that was neither covered nor rewritten is left to the start pass.
   Since STA-1511, `store_task_totals` prechecks `_benchmarks_with_eligible_outcomes` and
   passes zero-outcome benchmarks via `store_readers(..., empty_benchmarks=...)`, which
   still deletes stale reader rows and updates the manifest while skipping `reader_totals`.
   Deleting a benchmark deletes its audience rows right after its totals, in the deletion
   transaction and again in the post-commit re-drop.
8. **A failed reader write is recovered, not lost.** Each benchmark's reader write runs in its
   own savepoint. A failure rolls back that benchmark's reader rows and manifest, logs
   `leaderboard reader totals failed benchmark=<id> type=<exception> error=<message>`, and lets
   the drain's owner writes commit. A lock-order error is not caught. The drain then stamps
   that manifest on generation -1, which no owner generation equals, so the readers read as
   uncovered even when their owner was not written. It does the same for a holder it left
   unwritten because its state could not be read. That stamp is outside any reader savepoint,
   so a failed stamp fails the drain's step for that family: the step's savepoint rolls back its
   owner and reader writes together, and the family's queue rows are kept for the next change.
   The next drain that rewrites the owner rebuilds them whole; otherwise the start pass does.
   In `store_readers`, each live write whose whole store moves a benchmark from uncovered (or
   unread after `states_before` fails) to covered (`first_coverage_writes`), or whose benchmark
   holds a stored `analyze_reader_model_stats` or `analyze_reader_group_stats` row (one batched
   `UNION` lookup inside `_isolated` under `lock_owners`, falling back to asking all remaining
   live writes if that lookup fails so the drain's owner writes still commit), calls
   `request_rebuilds` (`cause="reader_totals"`), while failed savepoints and deleted-benchmark
   orphan cleanups ask nothing. The start pass,
   `backfill_reader_totals` after `backfill_task_totals`, stores each uncovered benchmark whole,
   each under its owner lock and in its own commit, and calls `request_rebuilds`
   (`cause="reader_backfill"`) for each live benchmark it stores (skipping already-covered rows
   and deleted-benchmark orphan cleanups). It covers every custom benchmark and every
   id with an audience row, logs `leaderboard reader totals backfill benchmarks=<n> stored=<n>
   ms=<n>`, and fails the pass after the rest are stored, so the pass is retried.
9. **A change the drain never sees is routed as debt (STA-878c).**
   - *Capture.* Each table in the table below has its own `capture_reader_change_<table>()`
     function (revision `0f5f56b23476`), rendered with no dynamic SQL from
     `reader_changes.CAPTURE_SOURCES`, of which the migration keeps a frozen copy. Its triggers
     run in the writer's statement. An update fires the function once per row, and only when the
     row's compared columns are `IS DISTINCT FROM` their old values, so an update that changes
     none calls no function. An insert or a delete fires it once per statement, and a statement
     with no rows returns at once. Each call appends one `reader_change_asks` row naming the
     benchmarks, run groups, task families and configuration digests of its old and new rows,
     and sends `queue:reader-changes`; a multi-row update appends one ask per changed row. A
     TRUNCATE appends an `everything` ask. The triggers are immediate, so ADR-0054's deferred
     lock order gains no pass. Updates moved to row triggers after statement triggers with a
     dynamic compare added 26 % to 325 % (median) to updates that changed nothing.
   - *Two update triggers differ.* `score_refresh_queue` compares its whole row
     (`OLD IS DISTINCT FROM NEW`), which is every column it has; a test pins that column set.
     `trial_outcomes` also names its compared columns in `UPDATE OF`, so the projector's
     projected_at-only write fires nothing. `UPDATE OF` misses a compared column that a BEFORE
     trigger sets without the statement naming it. On 2026-12-16 an uncut
     `git grep -n -i -E "BEFORE (INSERT|UPDATE|DELETE|TRUNCATE)" -- services/api/migrations`
     gave 99 lines in 46 files, and none of those files mentions `trial_outcomes`; the nine
     sites that take their table from a variable (eight of those lines and one spelled
     `BEFORE {events}`) loop over lists without it. App code creates no BEFORE trigger on it,
     and the scratch database at this revision has none. A BEFORE trigger later added to
     `trial_outcomes` must set no compared column, or this trigger drops `UPDATE OF`.
   - *Routing.* The control worker's `reader_change_asks` consumer reads every visible ask
     `FOR UPDATE`. For each benchmark an ask can move it inserts `reader_change_debts
     (benchmark_id, ask_id, families)`, deletes exactly the ask ids it read (no watermark) and
     asks those benchmarks' rebuilds, all in one commit. Asks reach benchmarks through current
     state and through each manifest's stored dependencies: a group through `run_groups` and
     manifest `group_ids`, and a family through `_holdings` of it, the families a returned fork
     counts under and the forks returned to it, and manifest `held_families`. A digest reaches
     the benchmarks with totals in that configuration, and `everything` reaches every benchmark.
     A family's debt names its families, and any other debt is whole.
   - *The reader step.* `store_reader_debt` runs after rounds and before the Model and Standard
     reader pages in `rebuild_benchmark`. Under the owner lock it
     rewrites the answer and deletes exactly the debt rows it read, in one commit. The rewrite is
     narrowed when every debt names families and the answer is covered, and whole otherwise. A
     failure keeps the debt and fails the pass, which the workflow reruns, and
     `ask_owed_rebuilds` starts every benchmark with debt at the start pass. The step never waits
     for a pending or failed score row: that row's own dequeue, failure or retry asks again.
   - *Dependencies.* The manifest stores `group_ids` (the benchmark's run groups) and
     `held_families` (families held by member or slot, every family a fork return ties to
     one, both the forks returned to it and the parent of a held fork, and the families its
     answer holds). `returned_pairs()` states that relation once, for routing and for these
     dependencies, so `reader_fresh` also sees a change to a held fork's parent.
     `READER_WRITER_VERSION` is 2, so every 878b manifest reads as uncovered and the start pass
     rewrites each one once.
   - *Freshness.* `reader_fresh(benchmark_id)` is one SQL expression. It holds in the reading
     statement's snapshot only when the answer is covered as in decision 7 and has its
     dependencies, the benchmark owes no debt, no waiting ask names the benchmark, one of its
     groups or families, a digest its totals hold, or everything, and no score queue row names
     one of its families. Its `replaced_keys`/`replaced_rows` check aggregates the benchmark's
     `audience:ordinary` rows once by `task_key` and compares them against one `unnest` of the
     manifest arrays via `FULL OUTER JOIN`, and `ix_leaderboard_task_totals_writer_version`
     (`(owner_kind, owner_id, creator, writer_version)`) lets the `writer_version <
     WRITER_VERSION` check run index-only. The digest clause reaches the benchmarks routing does,
     so a digest ask leaves every other benchmark fresh. The readers' Model page step reads it
     (decision 10).
   - *Not captured.* Accounts, identities, organization members and shares: the scope is built
     with no account (decision 2) and reads none of their columns, and each read checks the
     reader's own grant. A run group's pause, cancel, submitter and organization:
     `_group_round_scope` (`leaderboard_groups.py:178-314`) reads none of them, and runs they
     start or stop arrive as membership and job rows.

   Every term the ordinary scope reads, with what records its change and the key that reaches
   benchmark B. "Queue" is the existing `queue_score_refresh` trigger on that table: its row's
   insert and dequeue ask for the family through the `score_refresh_queue` capture.

   | Term | Columns read | Recorded by | Key that reaches B |
   |---|---|---|---|
   | `task_visible_to(None, B)`: `public_task()`, curated or listed and accepted | `tasks.visibility`, `state` | queue on `tasks` | family, held by B |
   | `public_task()`: `public_member()`, T in a published, live P, approved | P's `visibility`, `archived_at`, `deletion_started_at`; P's `custom_benchmark_tasks`; `tasks.generated_origin` | capture on `custom_benchmarks` and `custom_benchmark_tasks` (P and its members' families); queue on both and on `tasks` | family, held by B |
   | `public_task()`: `returned_fork()` | `task_run_returns` fork and parent; parent `tasks.visibility` | capture and queue on `task_run_returns` (parent and fork); queue on `tasks` | parent's family, held by B with its forks; a held fork's parent is held too, so a parent's change reaches and unfreshens its forks' holders |
   | `task_visible_to(None, B)`: B's own approved member while B is unpublished | B's `custom_benchmark_tasks`; B's publication columns; `tasks.generated_origin` | capture on `custom_benchmark_tasks` and `custom_benchmarks`; queue on `tasks` | benchmark B |
   | newer task versions (`pinned_version_of`) | `tasks.org`, `name`, `version`, `digest` | capture on `tasks` (`digest`); queue on `tasks` | family |
   | `shared_group(None, g, B)`: the group's benchmark and its publication | `run_groups.custom_benchmark_id`; `custom_benchmarks` publication columns | capture on `run_groups` and `custom_benchmarks` | benchmark and group (old and new side) |
   | `shared_group`: `~private_group` | `run_groups.owner_only`; `run_group_task_revisions` | capture on both | group |
   | `shared_group`: `~unapproved_group` | `run_group_tasks`; `tasks.generated_origin` | capture on `run_group_tasks`; capture on `tasks` (`generated_origin`, keyed by each `run_group_tasks` group of the task); queue on `tasks` | group, so one member's mark rebuilds every family of each of its groups; family |
   | slots and membership (`MEMBERSHIP_TABLES`) | `run_group_tasks`, `run_group_jobs`, `run_group_attempt_executions`, `run_group_attempt_slots`, `run_group_attempt_current_executions` | capture on each | group |
   | `trial_evidence_allowed(None)` | `trials.owner_only` | queue on `trials` | family |
   | `trial_evidence_allowed(None)`: `job_evidence_allowed(None)` | `job_submissions.harbor_job_config` privacy | queue on `job_submissions` | family |
   | scored evidence | `trial_outcomes`, `job_outcomes` | queue for the drain's own writes; capture of their backfills' UPDATEs | family |
   | page inputs | `benchmark_membership_snapshots`, `leaderboard_groups`, `leaderboard_model_settings`, `leaderboard_model_groups` | capture on each | benchmark B |
   | configuration efforts | `configuration_observed_efforts` | capture | digest |

10. **The readers' Model groups page is stored (STA-879, Model), and served by decision 11.**
    After the reader step, `rebuild_benchmark` calls `store_reader_model_pages`. It scores the
    benchmark's one model setup with no principal, from `reader_folded_evidence`: the owner's
    rows outside the manifest's replaced keys plus the readers' rows, read only while
    `reader_fresh` holds. Tasks and runs use the terms `reader_group_scope` counts with. The page
    goes to `analyze_reader_model_stats`, which Zero does not publish, so its evidence parts stay
    in the row. Its page id is derived with audience `audience:ordinary`; owner page ids are
    unchanged. The row is stamped with the manifest generation, base generation and owner page
    build it used; its write transaction takes `_share_benchmark`, `lock_owners`, then `lock_setup`
    in that order (exiting cleanly with `RebuildPass()` when `_share_benchmark` finds the benchmark
    gone), serializing against both reader-totals writers (`lock_owners`) and external setup builds
    (`lock_setup`). Under those locks a build whose stamp disappeared or turned unfresh is
    dropped (`RebuildPass()`), and one whose fresh stamp moved is dropped with
    `RebuildPass(again=True)`. External setup stores outside `rebuild_benchmark`
    (`store_model_group_settings`, opting in via `ask_reader_rebuild=True`) check under `lock_setup`
    and ask a benchmark rebuild (`cause="model_setup"`): on a benchmark page write (`page is not None`)
    when there was no prior stored page (`kept is None` or `kept.page is None`, even without a
    `computed_at` change) or `AnalyzeModelStats.computed_at` moved and either `AnalyzeReaderModelStats`
    holds `settings_id` or `LeaderboardTotalsAudience` holds `(benchmark_id, 'audience:ordinary')`,
    and on deleting an existing `AnalyzeModelStats` row (`page is None` and `kept is not None`) only
    when `AnalyzeReaderModelStats` holds `settings_id` (`deleted=True`); `rebuild_model_group_settings`
    and `store_reader_debt` keep no self-ask. A row with no page
    (no saved group, or a setup the readers' read refuses with `BenchmarkRevisionNotFound`) means
    readers have no stored page and are scored live; it never means an empty leaderboard.

11. **A covered ordinary reader is served that page (STA-880, Model).**
    `_stored_model_page` asks `reader_stored_page` (`ordinary_reader.py`) before the owner's
    stored page, for a signed-in reader on a benchmark who is not its owner. Every check below
    holds or the read goes on as before (owner store, live read or Building), logging
    `leaderboard_reader_miss reason=<reason>` through `info_line`, which production reads under
    its WARNING root, with no account or benchmark id: `operator`, not an admin;
    `no_grant`, the benchmark is published and live, or shared with the reader (`audience_statement`);
    `organization`, the reader is not a member of the benchmark's organization, in any benchmark
    state, since that audience reads more than the readers' answer; `extra`, on a
    benchmark that is not published and live, no private or unapproved run group, owner-only
    trial or private-configuration job of their own in the benchmark, and no version of a family
    on the page that they can see and the audience cannot (`extra_terms`), each term an `EXISTS`
    from the reader's own rows; `stored`, the row holds a page built on the current stamp
    (`reader_page_stamp`, so `reader_fresh`) whose evidence parts restore and which
    validates (`_answer_reader_page`). A page that is absent, moved or damaged returns none and the
    read goes on as before, so this branch never answers Building or an empty board itself
    (`analyze_reader_model_stats` has no notify); until the owner's own page is rebuilt after a
    definition save, that older read is Building, as it was. Since 2026-12-24 `_stored_model_page`
    also logs which stored page answered, or why none did (`leaderboard_store_read answer=`), so a
    miss that the owner's page then served can be counted. On a published and live benchmark
    (`public_benchmark`, `task_access.py:60-67`) the older read counts the shared scope for
    every account: groups (`visible_benchmark_runs`, `leaderboard_groups.py:143-144`, and the
    round scope's `live` branch, `:233-245`), trials and jobs (`trial_evidence_allowed(None)`
    with no draft, `:322-331`), the lineage walk (`non_direct` and `crossed_root` filtered by
    `live`, which holds, and `lineage_ok` equal to `shared_ok`, as for the readers, `:367-381`)
    and tasks (`public_task()`, `:471-475`). The readers' answer reads the same rows there,
    since `shared_group`'s benchmark grant and
    `_scoped_benchmark_member` both require `~public_benchmark()`
    (`benchmark_access.py:199-221`; `task_access.py:274-286`). No reader's own rows reach the
    page, so `extra` is not run. The admission read selects `public_benchmark()` as `live`, from
    the row that gives `granted`. The check applies outside live publication, including an
    archived benchmark or one being deleted. The page is cut by the read's sort, offset and
    limit and carries the read's own score flags. It also names the owner's build it follows
    (`board_computed_at`, from `owner_computed_at`, STA-1544, 2026-12-24), since its own time is
    later and Analyze compares the rows' board with the one its status names. No new table, index,
    timer or cap: the checks reuse `public_benchmark`, `benchmark_grant`, `own_organizations`,
    `visible_to` and `reader_fresh`. A definition save needs no separate mark read: capture on
    `leaderboard_model_settings` and `leaderboard_model_groups` makes `reader_fresh` false in the
    save's own commit. Decision 12 describes how Standard serves its reader pages.

12. **Standard pages share the readers' evidence and have their own partitions (STA-879a).**
    After Model, `store_reader_group_pages` scores the current revision of each saved group,
    including the implicit legacy group on an untouched benchmark. On a private benchmark, the
    ordinary audience can see different runs and task versions from the owner. The scorer
    chooses the default and other partitions from the readers' inputs. Each row in
    `analyze_reader_group_stats` belongs to one benchmark, group and partition. It keeps the
    audience-specific page id and evidence parts as in decision 10.
    Zero does not publish the table. A group the scorer refuses gets a stamped
    row without a page. A group that loses its last eligible attempt can have a real empty page.
    Summaries and dataset setups remain separate work.

    A benchmark's Standard pages change in one transaction. Scoring runs first, outside it.
    The writer takes a key-share lock on the benchmark, then the owner lock. It checks
    `reader_fresh`, both manifest generations and the digest of the ordered definitions and
    legacy settings again. A changed stamp discards the build and asks for another pass.
    A missing benchmark or stale answer discards the build without a retry from this step.

    STA-881 R6 serves the Standard reader page over REST when a non-owner requests a
    saved group without naming a revision. It selects the audience's default or the
    partition requested and checks the two manifest generations and `reader_fresh`
    in the same statement as the grant, organization and additional-evidence checks
    from decision 11. The version check covers every partition's task families in that
    group. Operators skip the reader page. A miss keeps the owner-store and live paths.
    The response uses the reader row's time and names the corresponding owner
    partition's build when it exists. Evidence restore, filtering, sorting and paging
    use the same read helpers as Model.

13. **Reader grants have their own withdrawal rule.** [ADR-0129](adr-0129-reader-page-grants.md)
    records the database contract for direct shares on Standard and Model pages.
    The read-time checks in decisions 11 and 12 still apply to REST.

## Consequences

- STA-878a changes no behavior: nothing in production calls the new functions. STA-878b writes
  the readers' rows and manifests in the drain and the start pass, and nothing reads them until
  STA-879.
- Every statement that writes a benchmark's owner rows also upserts its generation row. The
  migration's `CREATE TRIGGER` holds a SHARE ROW EXCLUSIVE lock on `leaderboard_task_totals`,
  which stops totals writes until its transaction commits, so it ships in its own release.
- On a scratch PostgreSQL 18 benchmark with 3,200 owner rows (2026-12-16), the triggers added 0.5 %
  to an owner rewrite (median 4,236 against 4,217 ms), and the readers' narrowed write added 67.2 ms
  (10.3 %) to the drain's one-family totals lap (median 720.1 against 652.9 ms).
- STA-878c's migration (`0f5f56b23476`) creates 67 capture triggers on 19 tables, holding a SHARE
  ROW EXCLUSIVE lock on each until it commits, so it ships in a release of its own, after the
  releases of 878b's `2af575335cb5`, STA-1024-A's `1024a7c3e9b1`, STA-983's `c4e8a91b2d70` and
  STA-938-D's `3df9c1a670b2`, the revision it follows.
  On scratch PostgreSQL 18 (2026-12-17, 172 trials over four benchmarks), creating one table's
  function and triggers took 1.0 ms (`score_refresh_queue`) and 2.4 ms (`trial_outcomes`), and
  the whole upgrade from `3df9c1a670b2` 2.24 s, alembic start-up included.
- The start pass rewrites every 878b manifest once. On that scratch database it stored all four
  version-1 manifests in 206.3 ms after the upgrade, and all seven (three more seeded since) in
  274.6, 266.8 and 726.2 ms on three later rewrites. Production's benchmark count and time were not measured (no production access).
- The same scratch run executed `reader_fresh` on PostgreSQL: each of its 14 clauses, made false
  alone in a rolled-back transaction, turned it false, and three controls (an ask, a queue row and
  a debt for another benchmark) left it true. The run found that the replaced-key count, two
  subqueries deep, joined every manifest; `.correlate(manifest, expected)` fixed it.
- T42 (2026-12-17) replaced those two `O(rows x keys)` correlated subqueries with one
  `GROUP BY task_key` + `FULL OUTER JOIN` against one `unnest` and added
  `ix_leaderboard_task_totals_writer_version` concurrently (`20261217_totals_writer_version_index`),
  eliminating the `Seq Scan` on `leaderboard_task_totals` when checking `writer_version < 3`.
- On the same database, a routing pass over one family ask took a median of 6.0 ms, and the
  reader step on a 20-task, four-configuration benchmark took 39.9 ms narrowed to one family and
  51.7 ms whole (10 warm runs each).
- The run also covers a benchmark holding only a returned fork: its stored dependencies name the
  fork's parent, so it reads not fresh while a change to the parent waits, and routing owes it
  both families.
- It also covers an approval mark. One member of a group over two families was marked
  unapproved: the mark's ask named the group and routing owed the benchmark whole. After the
  step, the other family's reader rows were replaced with no rows, because the whole group is
  hidden.
- Write cost on that scratch database (2026-12-16): 31 timed pairs per case after 5 warm, each
  pair run with the capture triggers on and off back to back in a shuffled order. Loads are
  `/proc/loadavg`'s 1-minute figure, which refreshes every 5 s, so one short run reads one value.
  A statement that changes nothing asks nothing. Before the last two trigger changes (load 2.23
  to 2.33): `trial_outcomes` every row, projected_at only, +1.5 %; `job_outcomes` every row
  +8.6 %, one row +8.9 %; `run_group_jobs` on-conflict re-insert +2.7 %, every row +1.4 %, one
  row +1.8 %. On this shape (load 3.43): `trial_outcomes` one row, projected_at only, +1.0 %;
  `score_refresh_queue` one row +2.4 %, every row (40 rows) +20.0 % (0.140 against 0.117 ms).
  That last case sits at the floor of any row trigger: on the same statement a `WHEN (false)`
  trigger read +12.5 % (load 2.15) and −4.3 % (load 1.72), and this whole-row WHEN +8.1 % (load
  1.72) and +20.0 % (load 3.43). The app's own no-op queue update, the private-family bridge's
  `xact_id` bump, touches one row per family per statement, the one-row case.
- A real change asks once per changed row on an update and once per statement on an insert or a
  delete, and pays for its ask (load 2.23 to 2.33, before the last two trigger changes). Every
  row of `trial_outcomes` (172) took 7.383 against 3.505 ms (+110.6 %, 172 asks) and every row
  of `job_outcomes` (172) 4.083 against 0.623 ms (+555.0 %, 172 asks); one row of each +49.5 %
  and +47.4 %. `score_refresh_queue` every row (40) +2.3 %, one row +9.3 %. Deleting and
  re-inserting `run_group_jobs` rows in one transaction +1.4 % (every row) and +11.1 % (one row),
  two asks each.
- The `tasks` capture finds a marked task's groups by scanning `run_group_tasks`, which has no
  `task_id` index; no index was added (2026-12-17). Synthetic groups were loaded on scratch,
  and the same 31 shuffled pairs were run, timing one task's `generated_origin` change (the
  guard's mark write) and a no-op update.
  - At 1M rows (load 3.38 to 3.83) the mark write took 207.5 against 132.7 ms (+74.8 ms).
  - At 5M rows (load 3.09 to 4.04) it took 881.6 against 450.6 ms (+431.0 ms).
  - Each wrote one ask naming the task's 5 groups. The write without the capture also grows
    with the table.
  - A no-op update read +1.3 % at 1M rows and −0.1 % at 5M. Production's row count is not
    measured.
- A reader whose access differs from the ordinary class, such as an organization member, an
  operator or the submitter of owner-only runs, is not covered by the shared answer. They keep
  today's live read until personal answers exist (STA-882).
- Comparing types strictly can replace a family that an untyped comparison would call equal.
  That costs a stored row and never shows a wrong answer.
- STA-879 Model's migration (`2c0ad28c06cb`) creates `analyze_reader_model_stats` with foreign
  keys to `leaderboard_model_settings` and `custom_benchmarks`, holding a SHARE ROW EXCLUSIVE
  lock on each until it commits, so it ships in a release of its own, before STA-879a's.
- STA-879a's migration (`879a6b3e4d21`) ships in its own release. Its foreign key holds a
  SHARE ROW EXCLUSIVE lock on `custom_benchmarks` until commit, blocking writes. On scratch
  PostgreSQL with 17 synthetic benchmarks, matching the production count on 2026-12-17,
  a competing writer lock triggered the migrator's two-second lock timeout. After release of
  that lock and a five-second backoff, the successful CREATE through commit acknowledgement
  took 9.08 ms (`95a346936`). This bounds the local hold. Each lock wait has its own timeout,
  and the migrator sets no total retry limit.

## Rejected

- **Scoring live on each GET.** This is the read being replaced. On 2026-12-12, 12 of 35
  Standard GETs logged `viewer`, with a median of 1,876 ms against 577 ms for the other 23.
- **Filtering the owner's totals to each reader's access at read time.** Measured no faster
  and dropped on 2026-12-04 ([analyze board](../architectures/analyze-board.md)).
- **One answer per role or per organization.** Access depends on each account's own grants,
  submissions and memberships, so a pooled answer could show a member rows they may not read.
- **Folding replacements through the dataset creator rule.** It keeps the owner's family
  whenever the replacement has no rows, so a reader who lost every attempt would still see the
  owner's.
