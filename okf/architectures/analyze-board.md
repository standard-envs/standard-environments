---
type: architecture
title: "Analyze board: stored statistics per leaderboard group"
description: "How the Analyze Metrics board of each saved leaderboard group, on a custom benchmark or a public dataset, is calculated when scores change, stored, and read whole by the page."
resource: "services/api/src/ge_api/services/analyze_stats.py"
status: draft
tags: [architecture, analyze, leaderboard, statistics]
timestamp: "2026-10-28T12:00:00-04:00"
sources:
  - resource: "okf/datasets/custom-benchmarks.md"
  - resource: "okf/strategy/ge-analyze-implementation.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/migrations/versions/20261230_public_benchmark_rounds.py"
  - "services/api/migrations/versions/20261230_authorized_benchmark_rounds.py"
  - "services/api/tests/test_authorized_benchmark_rounds.py"
  - "services/api/tests/test_public_benchmark_rounds.py"
  - "services/api/src/ge_api/routers/analyze_status_http.py"
  - "services/api/src/ge_api/services/analyze_statistics.py"
  - "services/api/src/ge_api/services/analyze_queries.py"
  - "services/api/src/ge_api/db/tables/analyze_stats.py"
  - "services/api/migrations/versions/20261023_analyze_group_stats.py"
  - "services/api/migrations/versions/20261027_public_analyze_boards.py"
  - "services/api/migrations/versions/20261028_dataset_group_boards.py"
  - "services/api/migrations/versions/20261106_dataset_stored_pages.py"
  - "services/api/migrations/versions/20261126_heal_holed_group_boards.py"
  - "services/api/migrations/versions/20261202_benchmark_access_marks_boards.py"
  - "services/api/migrations/versions/20261208_member_access_keys.py"
  - "services/api/migrations/versions/20261229_trial_team_member_triggers.py"
  - "services/api/migrations/versions/20261217_reader_model_pages.py"
  - "services/api/migrations/versions/20261217_reader_group_pages.py"
  - "services/api/src/ge_api/services/reader_group_pages.py"
  - "services/api/tests/test_reader_group_pages.py"
  - "services/api/migrations/versions/20261028_analyze_board_parts.py"
  - "services/api/src/ge_api/services/analyze_parts.py"
  - "services/api/src/ge_api/services/analyze_team.py"
  - "services/api/src/ge_api/services/seat_grade_resolution.py"
  - "services/api/tests/test_analyze_team_parts.py"
  - "services/api/tests/test_analyze_team_document.py"
  - "services/api/tests/test_seat_grade_resolution.py"
  - "services/api/src/ge_api/services/leaderboard_evidence_parts.py"
  - "services/api/src/ge_api/services/analyze_rebuild.py"
  - "services/api/src/ge_api/services/leaderboard_model_groups.py"
  - "services/api/src/ge_api/services/ordinary_reader.py"
  - "services/api/tests/test_ordinary_reader.py"
  - "services/api/tests/test_leaderboard_model_refresh_decisions.py"
  - "services/api/tests/test_leaderboard_model_refresh_rebuild.py"
  - "services/api/tests/test_leaderboard_evidence_parts_decisions.py"
  - "services/api/src/ge_api/services/leaderboard_model_refresh.py"
  - "services/api/src/ge_api/services/score_projection.py"
  - "services/api/src/ge_api/services/pass_timing.py"
  - "services/api/tests/test_analyze_rebuild_driver.py"
  - "services/api/tests/test_rebuild_timing.py"
  - "scripts/time_board_rebuild.py"
  - "cli/tests/test_time_board_rebuild.py"
  - "services/api/src/ge_api/services/run_ends.py"
  - "services/api/src/ge_api/services/analyze_cells.py"
  - "services/api/src/ge_api/services/analyze_judging.py"
  - "services/api/src/ge_api/services/analyze_invented_claims.py"
  - "services/api/tests/test_analyze_invented_claims.py"
  - "services/api/src/ge_api/services/analyze_sectors.py"
  - "services/api/tests/test_analyze_judging.py"
  - "services/api/tests/test_analyze_sectors.py"
  - "services/api/migrations/versions/20261112_drop_board_config_sampled.py"
  - "services/api/src/ge_api/services/board_inputs.py"
  - "services/api/migrations/versions/20261103_trial_failure_class.py"
  - "services/api/migrations/versions/20261222_grader_failure_class.py"
  - "services/api/migrations/versions/20261103_analyze_board_cells.py"
  - "services/api/tests/test_board_inputs.py"
  - "services/api/migrations/versions/20261102_watched_groups.py"
  - "services/api/tests/test_analyze_click_only.py"
  - "services/api/migrations/versions/20261030_stored_flag_follows_mark.py"
  - "services/worker/src/ge_worker/workflows/analyze_rebuild.py"
  - "services/worker/src/ge_worker/analyze_rebuild.py"
  - "services/worker/tests/test_analyze_rebuild.py"
  - "web/src/data/analyze-board.test.ts"
  - "services/api/src/ge_api/services/dataset_groups.py"
  - "services/api/tests/test_dataset_groups_large.py"
  - "services/api/tests/test_analyze_checked_group.py"
  - "services/api/src/ge_api/services/stored_leaderboard.py"
  - "services/api/src/ge_api/services/leaderboard_totals.py"
  - "services/api/src/ge_api/db/tables/leaderboard_totals.py"
  - "services/api/migrations/versions/20261130_leaderboard_task_totals.py"
  - "services/api/migrations/versions/20261204_leaderboard_totals_creators.py"
  - "services/api/tests/test_leaderboard_totals_decisions.py"
  - "services/api/tests/test_leaderboard_totals.py"
  - "services/api/tests/test_leaderboard_totals_stored_whole.py"
  - "services/api/src/ge_api/services/benchmark_reader_totals.py"
  - "services/api/tests/test_benchmark_reader_totals.py"
  - "services/api/src/ge_api/services/reader_changes.py"
  - "services/api/migrations/versions/20261216_reader_change_asks.py"
  - "services/api/tests/test_reader_changes.py"
  - "services/api/tests/test_leaderboard_store_only.py"
  - "web/src/data/leaderboard-group-owners.ts"
  - "services/api/src/ge_api/services/board_keys.py"
  - "services/api/src/ge_api/services/authorized_analyze_grants.py"
  - "services/api/src/ge_api/services/public_analyze_inputs.py"
  - "services/api/migrations/versions/20261217_public_analyze_status.py"
  - "services/api/migrations/versions/20261230_authorized_analyze_board_grants.py"
  - "services/api/migrations/versions/20261230_shared_analyze_grants.py"
  - "services/api/migrations/versions/20261230_dataset_analyze_board_grants.py"
  - "services/api/migrations/versions/20261130_analyze_board_keys.py"
  - "services/api/tests/test_analyze_statistics.py"
  - "services/api/tests/test_analyze_statistics_parity.py"
  - "services/api/tests/analyze_statistics_support.py"
  - "services/api/tests/fixtures/analyze_statistics_golden.json"
  - "scripts/time_group_statistics.py"
  - "cli/tests/test_time_group_statistics.py"
  - "web/src/components/analyze-board/**"
  - "web/src/data/analyze-board.ts"
  - "web/src/data/analyze-team.ts"
  - "web/src/data/board-parts.ts"
  - "web/src/components/benchmark-analyze.tsx"
  - "web/src/data/analyze-run-ownership.ts"
---

# Analyze board: stored statistics per leaderboard group

The Metrics workspace of the Analyze tab shows one board per saved leaderboard group, on a
custom benchmark and on a public dataset alike (see "A public dataset's group boards").
Both kinds share one pipeline, one group bar and editor, and one page component. The
API calculates a board again whenever something it covers changes (scores, the group's
definition, members, settings, traces or case keys; see below), stores its document as
parts and rewrites only the parts that changed. The page reads the parts through Zero
when the viewer is served there, and the assembled document over REST otherwise. The
browser runs nothing in a container and calculates no run group's figure but a sector's, for a
measure the build stores no sector cells of (`foldedAxis`, STA-1506). SE Analyze (the agent
report) is separate and unchanged.

[ADR-0034](../adrs/adr-0034-analytics-label-sources.md) records the accepted sources
for agent precision/recall/F1, judge agreement with a reference judge and model-judged
hallucination on analyzed attempts. The native agent reward-dimension card
(ANALYTICS-UI-3) and per-viewer judge agreement with a reference judge
(ANALYTICS-AUC-DB, option B) are implemented below. ADR-0034 H1 hallucination indexing
and its card shipped in [#3909](https://github.com/davidbzyk/general-environments/pull/3909),
[#3894](https://github.com/davidbzyk/general-environments/pull/3894) and
[#3913](https://github.com/davidbzyk/general-environments/pull/3913); derived answer-key
metrics remain separate work.

## Model-group leaderboard refresh

The database-free refresh and evidence-part tests check held score marks, stale
build snapshots, evidence identity and digest validation before a page is restored, and
that a page whose rows carry their own evidence restores with no page id and no read.

Each saved model setup is stored on Standard's stored-page path (2026-11-02), one row per
setup keyed by `settings_id`: a benchmark's in `analyze_model_stats`, a dataset's (public
or personal) in `analyze_dataset_model_stats` (`analyze_stats.build_model_setup`). The row
holds the setup's whole Model groups page with `page_orders`, `page_id` and the coverage
columns Standard's rows carry, and the setup's Analyze board. The board keys each row by
its model group (`group:<hex>`), so two groups of one model keep two rows. `BOARD_OWNERS`
lists both tables, so marks, the permission pass and the owner workflow treat them as
boards, and the stored page flag triggers keep their `scores_updating` and `scores_stale`
current from the score queue and the board's mark. Deleting the setup, its benchmark or
its dataset deletes the row, and the row's trigger deletes its parts. The setup's old
`aggregate_page` and `aggregate_fingerprint` columns are gone.

The owner events Standard uses mark every setup of the owner, personal ones too:
`mark_family_boards` (each score-family change), `mark_member_boards` (a member or
settings change, by definition) and `mark_dataset_boards` (a publish, by definition) call
`leaderboard_model_refresh.mark_model_group_settings`; a Standard dataset group save marks
no setup, since no setup reads Standard groups. A score mark (a job of a run still going, below) reaches only the setups saving the changed family (`setup_families`); one that follows its benchmark's members (`follows_members`) saves no fixed set, so any changed family marks it. A save marks its own setup by definition. A mark sets `dirty`, inserts a row holding only the board for a setup not
built yet, and marks the board. `test_leaderboard_model_refresh_rebuild.py` covers those
marks, the build snapshot and definition digest, a rebuild that stores, discards or fails,
the marks it holds and clears, and the start-up backfill, with database-free inputs. The owner workflow (`rebuild_model_group_settings`)
rebuilds each marked setup in its own commit and clears only the marks it read before
the build; its worker run now continues as new past 1,000 history events even when Temporal does not suggest it (2026-11-23). A benchmark setup is built as the benchmark's current owner, never the
account that saved it. A public dataset setup is built from community evidence with no
account, and a personal one as its creator. A setup with no active owner or creator, or
whose saved tasks are unavailable, keeps no row. The score worker's start runs
`backfill_model_setups` once, which marks each setup holding a group, never built
(`computed_at` null, as the migration leaves every setup) and with no row; a setup whose
build stored nothing is left for a change to mark. No read marks such a setup since
2026-11-16, so a backfill that fails tries again on a failure-only doubling wait
(`retry_beside`) until it commits. A repair before it that fails (`project_queued`) arms
the same retry of the pass's repairs, so the backfill still runs.

A REST read serves the stored page when the reader may read everything it covers
(`leaderboard_model_groups.reads_stored_setup`): on a benchmark by Standard's rule
(`viewer_may_read_stored_page`), on a dataset every covered trial and every covered task
(`viewer_sees_every_task`). Otherwise it scores the owner's folded totals (STA-156, below). While a definition mark is on the
board, or when a read finds no page for a setup that is marked or was never built (its save
or the score worker's start-up backfill marked it), it answers Building and scores nothing
(2026-11-07), and since 2026-11-16 it writes and asks nothing: before then it marked a
never-built setup itself and asked for the rebuild. One built with no page (its build stored nothing: no active owner, or a
saved task its owner cannot see) has no build coming, so it scores the folded totals, as a saved group does
(STA-148, 2026-12-01, then live, logged `reason=unstored`, until STA-156); from STA-125 (2026-11-30) until then it answered Building and waited for a mark no change might write. A benchmark or dataset with no saved setup has no saved tasks, so its default groups score nothing; until STA-156 it logged
`leaderboard_live_read reason=default`. A preview scores the folded totals too. A reader who cannot see one of the saved tasks gets
409 before the stored page is consulted.

A custom benchmark's rounds are stored once, in the owner's principal, at the end of
`rebuild_benchmark` (a definition change is that same function). Header presence is the
stored signal: no header means the read is still live, and a covered reader
(`viewer_may_read_stored_page`) is served the stored rows while anyone else gets the live
build. Since 2026-12-16 (STA-868A, [ADR-0058](../adrs/adr-0058-custom-benchmark-rounds-freshness.md)),
`stored_benchmark_rounds` also carries a noncycling identity `generation` and deferred private
coverage columns (`coverage_group_ids`, `coverage_group_revisions`, `coverage_omissions`)
captured in one statement (`run_group_freshness.capture_rounds_coverage`) from private
FK-free `run_group_revisions` counters maintained in [ADR-0054](../adrs/adr-0054-deferred-settlement-lock-order.md)
pass 3. After that upsert, the same marker step withdraws affected public
and audience-specific rounds grants and requests fresh answers. The control
worker tries the signed-in audience first. Without a public answer, it
checks eligible owners, operators, direct sharees and shared organization
members separately
([ADR-0126](../adrs/adr-0126-public-custom-benchmark-rounds.md)).
Since STA-868B the Run scores GET checks access, rows and flags in one
read-only repeatable snapshot. On a live published benchmark, Run scores checks
access to every graded and ungraded trial and checks the remaining task versions
separately. A reader can see an aggregate that counts a readable trial on a
superseded version without gaining access to the task. The run checks and the
task list used for freshness stay unchanged.
An unchanged proof with no visible omissions skips
the finished-trial check. Otherwise it checks changed groups and visible omissions,
or every eligible trial if the proof is missing, invalid or for another generation.
On a live published benchmark, the GET checks the resulting candidate IDs for
both graded and ungraded trials in one query under the shared run group scope.
With no usable proof it retains separate checks under the viewer's scope.
Pause release stays in the writing transaction. It checks every eligible trial against
the held page on any uncertainty, including that transaction's pending revisions.
A completed run outside
every saved comparison still asks for that rebuild, so
the next pass refreshes the stored rounds. A pause asks it only while the stored page
lacks a finished trial the owner reads (`stored_rounds_behind`), as it builds only held
boards, so a second pause with nothing new asks no rebuild (2026-11-21; #2405 asked one
on every pause). Dataset rounds are not this route. The rounds
phase is that store; a dataset pass does not lap it and logs `rounds_ms=0`.

Zero serves the owner's page through `leaderboards.modelPage` (benchmark) or
`leaderboards.datasetModelPage` (dataset) through the page's stored keys, as Standard's
(2026-11-30, STA-74; `okf/architectures/zero-display-sync.md`, Stored page keys), with
no call to the API. A benchmark setup's page holds the keys a Standard page of
its benchmark holds; a dataset setup's holds `audience:signed_in` and `audience:evidence`
when public and `user:<creator>` when personal, each only while its holders read all the
page's trials and tasks. The setup's board is served by the board rule, unchanged: a
benchmark setup's to the benchmark owner alone, as Standard's, and a dataset setup's to
every signed-in reader when public or to its creator when personal (Delivery through
Zero). The `modelGroupSettings` metadata query and its shared 30-second reconcile timer
are gone; while Zero does not show the page, the REST page is not re-read on a timer, and
it re-reads each time a stored row Zero cannot cut changes, as Standard's (2026-11-03,
`okf/architectures/live-events.md`).

## When a board is marked and when it is calculated

A change never rebuilds a board in its own commit and takes no `analyze:` lock. It marks
the boards it feeds stale, and a rebuild runs later, once per board owner, asked for after
the commit (see "Marks and the rebuild"). The writers:

- **A run is scored.** `score_projection.drain` projects each queued task family, then
  marks its boards (`mark_family_boards`) unless the change cannot reach one, and in the
  family's savepoint marks the datasets pinning it for the round registry
  (`round_registry_marks`, see run-outcome-classification.md). Since STA-1511, when a
  drain has more than one ready family (`len(ready) > 1`), `_drain` runs all
  `_project_only` calls together with `_mark_and_dequeue_batch` (batching
  `refresh_publication_run_counts`, `refresh_canonical_task_counts`,
  `store_task_totals`, scoped `request_rebuilds`, and `_dequeue` while still calling
  `mark_family_boards` per family)
  inside one `_isolated` savepoint, rolling back all batch projections atomically and
  falling back to per-family `_isolated(_project_and_mark)` on any non-`LockOrderError`
  failure; `store_task_totals` also prechecks `_benchmarks_with_eligible_outcomes` so
  benchmarks with zero eligible outcomes for the rewritten scope delete stale rows and
  update reader manifests while skipping `scope_totals`. After its loop
  it moves campaign tiles (`follow_queued_jobs`) in savepoints of their own, passing the
  families of its family-wide rows so a task change's carried tiles follow too (2026-11-24).
  A campaign failure leaves the scores and marks written, and its `campaign_follow_asks` row
  repairs the tile ([campaigns](campaigns.md)). `follow_comparisons` runs next and writes a settled comparison's
  [measured verdicts](../strategy/ge-analyze-implementation.md), on the same terms: a
  failed one leaves a `comparison_asks` row that the worker measures by id, and a job in no
  comparison pays one read. That read
  (`_comparisons_of`) names the drained job ids twice, for the runs they executed and for the
  runs they regraded, and binds each as one array. Bound as two parameter lists, a drain past
  16383 jobs exceeded asyncpg's 32767-parameter limit; as arrays, a drain of any size, such as
  an automatic retry's replacements for one large source, still finds their comparisons. Each `drain`
  call given rows logs one `score drain` line, even when it raises and even when the
  unscored skip removes every row or the re-read under the family locks finds each
  already projected (then `families=0`): its families, its projected jobs, the
  statements its connection sent (counted by a listener for the call only; the jobs
  read and its planner and savepoint statements are gone, folded into the family read), and the milliseconds of the
  unscored skip, the projection, the run-end reads
  (`run_lock_ms`, every `runs_ended` call with its lock wait), the rest of the family loop
  (`marks_ms`), the leaderboard totals (`totals_ms`), `follow_queued_jobs` (`campaign_ms`), the comparisons and the whole drain. A
  failed or retried attempt counts in its step. `family_lock_ms` measures initial
  acquisition of the score-family locks before the marks loop begins.

  The marks sub-laps show the initial turn lock, owner locks, holdings reads and rereads,
  mark selection, and mark writes. They break down `marks_ms`. `owners` counts
  distinct holding owners the mark loop examined, and `setup_rows` counts rows it examined
  for model-group marks. Each read and write of the mark loop covers every holder of a kind
  at once: their benchmarks or datasets, saved groups, the groups' tasks, boards, stored
  trials, model setups, the mark upsert and the /rounds check. The ids go in as one array
  each, the mark upsert too (`mark_boards` inserts from `unnest`), so their holder count
  never reaches asyncpg's 32,767-parameter limit; the benchmark saved-group read matches
  every holder with one array (`group_owners.benchmarks_hold`), since any contributor may
  list a public task in as many private benchmarks as they like. Read
  one owner at a time, a family held by 30 benchmarks ran 544 statements a drain
  (2026-11-23), which held `trial_outcomes` past
  a migration's 2 s lock wait. Whether each builder may count the change is batched too:
  each reader hands `CountedBy.read_all` every (builder, families) pair it needs. That is
  one read of the builders' accounts (`identity.read_principals`, the accounts
  `can_sign_in` admits) and then one statement per builder, returning the index of each
  pair that counts. A builder's pairs go in as rows of one `unnest` of three arrays
  (pair index, org, name), joined to the families that builder's counted trials ran on (a
  returned fork's under its parent). `_counted_families` reads them once per builder as
  one union that scans its counted trials twice, once for their own tasks and once for
  returned forks' parents, so the
  statement grows with trials plus pairs, not their product: a 500-trial change against 180
  groups of 500 families took 3,363 ms checking each pair, 45 ms joined (2026-11-24).
  A custom dataset group is any user's to save, and one read carries every holder's
  groups, each builder's keys as arrays. Only a drain that passes the change's
  jobs (the scored and run-end branches of `_project_and_mark` in `score_projection.py`)
  asks each builder; a family-wide row marks without asking any. Each builder's statement
  binds its own jobs. A drain asks only through views `mark_family_boards` narrows to the
  families each owner holds (`change.on`), so a builder's keys, its listing's and each
  saved group's, go in as rows of one family-scoped arm; no drain asks a view of every
  family. One builder's arm binds 42 parameters, whether it holds a listing alone or a
  listing and saved groups, so its keys never meet the parameter limit however many
  saved groups list them.
  Since 2026-11-28 `CountedBy.read_all` sends **one statement per builder, in its key
  order, on the session and connection the read already holds**, rather than one union
  of one arm per builder. The union held one arm tree per builder in one statement and,
  through the compiled-statement cache, about 2.9 MB per builder after it returned:
  1,000 holders peaked at 3,010 MB and left 2,925 MB in `engine._compiled_cache`
  (clearing it returned the process to 31 MB), against 65 MB peak and 56 MB retained for
  the per-builder form at the same 1,000 holders, 115 s against 349 s. Both forms were
  run twice on this Mac against local PostgreSQL 18, one lane, a freshly seeded family
  each run and a warm page cache, with tracemalloc for Python memory and `ru_maxrss` for
  residency; the two runs agreed within 2 MB and 4 s. The suite's target was the lane's
  1,536 MB, and it now peaks at 735 MB in 62 s against 3,692 MB in 134 s. One builder's
  arm binds 42 parameters either way, so no statement is refused for its bind count and
  the halves-on-refusal path is gone; a driver error leaves from its own builder's send,
  and the change still projects on the same connection and transaction. Production asks about one builder per family (read on 2026-11-28: 15
  benchmarks, 12 saved groups, 2 dataset groups), so this is a headroom change, not a
  launch fix.
  The pause-only /rounds check still issues reads per eligible idle benchmark
  (`_rounds_owners` with `held_only` reads its owner's account and stored page).
  `db_ms` measures elapsed time within the driver's cursor calls during
  the drain, including lock wait, network time and client scheduling around the call.
  The difference from `total_ms` is elapsed time outside cursor calls.

  `projection_to_commit_ms` runs from the earliest successful projection in the drain to
  its outer transaction's commit. It is zero if the drain did not project or its transaction
  did not commit. The original `total_ms` still ends when the drain exits.
  The line's logger is opened at INFO
  by `ge_core.process_logging.info_line`, as the `process_cpu` line is, so it reaches the log
  in the API, whose root level is WARNING, as well as in the worker. A board reads
  only trials, so a queue row marks when it is family-wide (a task row inserted, changed or
  deleted), its job is gone or purged, or its job holds a trial (`_holds_a_trial`); a
  launch, an agent retry or a cancel before any trial landed holds none and marks nothing.
  A job's change marks only the boards that may count it (issue 1830, 2026-11-13): a
  board whose builder may read a trial of the change's jobs (`analyze_parts.CountedBy`, over
  `run_visibility.counted_trials`: `trial_visible_to` for an account,
  `public_task_trial_clause` for the community pool), or one already storing such a trial in
  `trial_ids` or `page_trial_ids`. The change's jobs are taken with their whole lineage
  (`score_projection.lineage_jobs`), since the projection rewrites it: a private retry still
  marks a board storing the attempt it replaced. A custom
  benchmark's boards and its model setups are built as its owner, a public dataset group,
  the dataset judge pairing and a public dataset setup from the community pool, and a custom
  dataset group and a personal setup as their creator (`_dataset_builder`,
  `leaderboard_model_refresh._setup_builder`). A run's end marks its families' boards by
  the same rule over every job the run executed (`run_ends.run_jobs`), in `drain` and
  in `ask_after_retry_decisions`. A cancellation can trigger the latter through
  `run_groups.request_groups_cancel`. A pause that leaves nothing launched still going
  marks only the boards a score mark holds ("A pause ends a run for its boards" below). The mark and its reason reach every reader through Zero
  and the stored page's `scores_updating`, so before this another account's owner-only or
  private-task run showed on a public board, or on someone else's benchmark board, when it
  was scored and when its run ended, though the rebuild counted nothing of it. A removal or
  a family-wide row still marks every board, since it can take data away. Boards stay one
  build per group for every reader. Each saved group, dataset group and model setup counts
  only a trial on a family it compares, or on a returned fork of one (`CountedBy.on`), so
  when a public run and another account's private run end in one call, a group or setup
  comparing only the private run's task stays clean even though the public run's job is in
  that call; the dataset judge pairing is marked only when a public group is.
  A run outside a group still moves three of its page's Evidence exclusions: "Run group not
  selected", "Task family not selected" and, on a custom benchmark, "Runs without eligible
  graded attempts". Since 2026-12-24 (STA-1532) the pass corrects them on every saved group
  it holds a stored page for and no mark (`analyze_stats._recount_groups`), and scores
  nothing. One statement per benchmark pass, or per pool a dataset's groups read (the
  community's and each custom group's creator's), counts the stored totals' attempts by run
  and by the family that ran, not by `task_key`, which is the slot's family and differs for
  a returned fork's attempt. The benchmark statement returns the owner's runs with their
  counts and regraded task versions (`ran_task_id != slot_task_id`, STA-1554), so the
  page's counts, named runs and regrade task coverage come from one read. A page is
  written only when any of them moved, under its group's lock; when runs or task coverage
  moved, its `page_id`, evidence parts and keys move in the same commit, so a reader who
  may not see a counted run or regraded task version is refused the page ("Which runs a
  page names" under "Reading a board"). A page marked,
  replaced or deleted since the count is left alone, and one missing an evidence part is
  marked for a rebuild. `computed_at` stays. An owner whose groups are all marked,
  unbuilt or legacy sends no such read. An owner with no stored totals, as after its last
  eligible attempt is deleted, is counted from live evidence (`owner_attempts`). A
  creator's own private run outside their dataset group may ask for no pass, so that
  group's count waits for the dataset's next one.
  A score mark's `changes` digests may name a job the board cannot count, which is harmless:
  `changes` is outside Zero's publication, and the narrowed rebuild recalculates those
  cells from what the builder reads. `skip_unscored` marks unfiltered because it only takes
  job-less task changes on families with no trial, Harbor job or stored trial or job
  outcome.
  No stored row is compared: a corrected judge score, which no stored outcome holds, marks
  like any other, and a job with a trial but no real change costs one mark. A family-wide
  row a task's change or delete queued, or a gone or purged job, is a removal (`_removes`):
  when the commit queued it, it projects in its commit and asks for the rebuild right after
  it, so nobody reads a removed trial on a stale board. Since STA-316 only the commit's own
  rows are checked: an older failed removal row no longer keeps a bulk or drain-only commit
  from waiting for the drain, which takes it with its family. A commit that only re-reads a trace
  (`leave_to_drain`) waits for the drain without this check, since it removes nothing, a private
  job's too. A task insert's row (`queued_by_insert`, which a
  trigger's third argument also sets, as the benchmark publish trigger does) removes nothing,
  so across several families it waits for the drain, which marks its boards there, as one
  family does when every row the commit queued is `drain_only` (STA-316's access triggers,
  below); until
  2026-11-06 a publish marked and projected every family it added inside its commit. `drain_queued` (the score drain) and `project_queued` (its
  start-up pass, which marks every dataset with tasks once for the round registry before its families)
  project queued families and mark the same way. Both first drop, in one
  pass over the whole queue, the rows of every family with only family-wide rows and no
  trial, Harbor job or stored trial or job outcome.
  `skip_unscored` checks under each family's projection lock. It marks a new benchmark's
  unscored tasks as a set, and the datasets pinning each skipped family for the round
  registry, so a parent only a returned fork's runs fill still registers its round.
  A commit that projects in place skips the same way.
- **A group is saved.** The group save route marks the groups whose saved definition
  changed (`why = definition`) and keeps their boards, so lagging readers still find them;
  a group with no board gets a placeholder row (no document, only its mark) so the page has
  a `board_id` to subscribe to. A save that only removes or reorders groups deletes the
  removed groups' rows and renumbers `group_position` itself (`_renumber_groups`), under
  the lock the save already holds and the benchmark's judge lock, and marks the judge pairing.
- **A benchmark's members or leaderboard settings change.** Its legacy group compares the
  member list and the tasks the settings select, so each public member edit
  (`create_custom_benchmark`, `append_forks`, `append_owned_tasks`, `set_member_order`,
  `replace_owned_tasks`) and the settings route call `mark_member_boards` once, on the
  final member list. Any other group names its own tasks, so it is marked only when a member
  version it names, or any version of a family it compares, is dropped or added. Moving a
  member to another version of its task (`repoint_members`) batches `_mark_member_boards_batch` with
  `[old.task_id, new.task_id]` over the moved benchmarks, marking each one's model-group settings,
  legacy group, and any saved group naming either version or comparing its family. It takes the
  affected benchmarks' judge locks in id order and asks each affected owner after commit. Deleting a
  member's task version (`task_deletion.remove_version`) marks the same boards, read before
  the row goes, and asks for their rebuild after the commit. The rebuild compares only current
  members' families (2026-11-05): a family that left the benchmark is dropped from each saved
  group and model setup naming it, whose board is rebuilt over the rest and stops recording
  that task's id; re-adding a version of the family brings it back to a group or setup that
  still names it, while one saved in between stored what its editor showed and no longer does.
  Only a group left with no task keeps no board, and its row stays, blank (`_blank_board`).
  An add, drop or repoint on any custom benchmark (private benchmarks included since
  STA-441 PR 2, revision `d9a5b3f82c14`) queues the member's family as a drain-only row,
  so the drain marks affected boards and refreshes per-viewer task counts; previously
  STA-316 filtered out private benchmarks with no share. Since STA-316 a trigger does
  this for every writer ("A member of a custom benchmark is added, dropped or repointed"
  below).
- **A trace is read; a case key is filled.** Both fire the same queue trigger, so they mark
  like a score change when the projection finds a changed input.
- **A team's stored seat is written.** Since STA-1838 (2026-12-29) an insert, a delete, or an update of any
  `trial_team_members` column but `startup_error`, `trajectory_path` and `trace_digest` queues the trial's
  family and job, once for each statement that writes its seats. The row is `drain_only` and
  `queued_by_insert` on all three events, so a commit that writes only seats waits for the drain where the
  process can start one, a private run's too, and one that also writes its trial projects as before and takes
  the seat row with it. The row names the job, so it is a metric re-read ("Run ends" below) and ends no run; a
  trial with no job queues its whole family, as an access change does. Since STA-1840 (2026-12-29), team
  boards read `trial_team_members` on `trial_outcomes.root_trial_id` during `_document()` in autocommit
  `reading()` ([ADR-0111](../adrs/adr-0111-team-agent-analytics.md)).
- **A seat grade or its report is written.** `trial_seat_grade_reports` and
  `trial_seat_grades` queue the grading trial's family and job on insert, delete or
  a change to watched fields when that trial joins a task. These are drain-only rows;
  the score drain expands job lineages when it selects affected boards. Changes to
  `activity_state` or `activity_provenance` on a root seat join the existing member
  refresh trigger.
- **A seat's metrics are written, or a seat's gateway call arrives.** Since STA-1839 (2026-12-29) a
  write to `trial_actor_metric_projections` queues the same kind of row, except an update of its first-token
  columns alone. A successful call on a `seat/<name>` route that is timed or names a session queues the job that
  owns the route, and the drain then refreshes that seat's first-token times. Since STA-1840 (2026-12-29),
  team boards read `trial_actor_metric_projections` on `trial_outcomes.root_trial_id` during
  `_document()` in autocommit `reading()`.
- **A dataset is published; a dataset group is saved or removed.** `mark_dataset_boards`
  marks the dataset's boards and asks for the rebuild after the commit. A publish
  (`_publish_locked`) and a version removal (`mark_removed`) mark through
  `project_then_mark`: when the drain runs inline, its campaign follow waits until the
  boards are marked, since a queued job can be a campaign tile's run and a transaction
  takes board marks before campaigns.
- **A trial enters or leaves the public pool.** The queue's triggers watch a task's
  `visibility` and `state`, a trial's `owner_only` and `skill2env_task_origins`; the job of
  an `owner_only` trial holds a trial, so the flip marks. A search with `rg` found no
  post-creation writer of `trials.owner_only` or `RunGroup.owner_only` (not exhaustive).
- **A task share is granted or revoked.** An insert or delete on `task_shares` queues the
  shared version's family (all jobs), so the boards that count it mark as a visibility
  change does. A repeat grant only sets `can_edit` and `granted_by`, which no stored page
  read depends on, so an update has no trigger. The migration also queues the family of
  every share already stored, as a new grant does, so a board built before it is marked.
- **A benchmark share is granted or revoked.** An insert on `custom_benchmark_shares`
  queues the family of every member of that benchmark (all jobs), because a grant lets its
  grantee read those members (`benchmark_grant` in `task_access.py`) and so changes what a
  stored board counts, such as a regrade on a version only that grant makes readable. A
  repeat grant only sets `can_edit` and `granted_by`, so an update has no trigger. The
  grant's migration queues every member family of every share already stored, one queue
  row per family, a one-time load that was not measured and has no cap. Since STA-316
  (2026-12-02) a delete queues the same families, since a revoke takes that version out of
  the grantee's own benchmark scope and so out of its stored totals. A hard delete
  (`benchmark_deletion.delete_benchmark`) takes the shares and members by FK cascade, which
  no statement trigger can join, so a `BEFORE DELETE` row trigger on `custom_benchmarks`
  (`queue_deleted_benchmark()`) queues the member and run-group families of any deleted
  custom benchmark (private, shared, or public since STA-441 PR 2, revision `d9a5b3f82c14`)
  before the row goes, and `custom_benchmarks` updates queue on any live-ness or `owner_id`
  change across member and run-group families. Archive and deletion start leave a grant readable
  (`shared_task` reads ignore them), so only the hard delete closes it.

  Every row these access triggers queue, the grant's included since STA-316, is flagged as
  added (`queued_by_insert`, so it counts as no removal) and as `drain_only`. Since STA-441
  PR 2 (revision `d9a5b3f82c14`), `queue_score_refresh()` (when `drain_only` is true and
  `job_id IS NULL`) and `queue_deleted_benchmark()` coalesce outstanding unlocked
  `drain_only` asks per family via `SELECT ... FOR UPDATE OF q SKIP LOCKED`, updating
  `xact_id = txid_current()` (and ANDing `queued_by_insert`) and inserting only when no
  unlocked row was bumped (`NOT EXISTS`). `_project_families` first drops unscored families
  in keyset pages of `SWEEP_FAMILIES`, then takes one family per commit in the order the
  worker-loop runbook's score drain section gives (people's changes, then metric re-reads). Lock
  order and no-lost-event invariant: both triggers (`queue_score_refresh`,
  `queue_deleted_benchmark`) and drains (`_still_queued`, `_dequeue`, `_fail`) acquire
  `score_refresh_queue` row locks in `queue_id` order with `FOR UPDATE SKIP LOCKED`, so no
  transaction ever waits on a queue row lock and `score_refresh_queue` cannot participate
  in a deadlock cycle (including with writers such as `set_role` or share revokes that
  bump a queue row before locking member rows). If a drain locks the row first, a
  concurrent writer skips it and inserts a fresh row for the next drain; if a writer locks
  and bumps the row first, the drain skips it without deleting it and requests a follow-up
  drain (while worker passes also re-check `queue_waits()`), so the next drain projects
  the writer's committed changes — or still drains the row if the writer rolls back. Since revokes,
  unpublishes, member drops and role changes before STA-316 queued nothing, its migration
  queues once each distinct family a custom benchmark holds or one of its groups' slots
  names (a slot keeps a family that left), flagged the same way, a one-time pass the
  worker's drain rebuilds in its normal batches.
  `project_pending` sends a batch whose own rows are all drain-only to the background drain
  even for one family, whatever older rows of that family still wait, an older removal
  included, so no request that changes access projects in its own commit, where a revoke
  or role change holds the board-key lock (`lock_board_keys`) that a board rebuild takes
  after marking. `ge users set-role`, whose process names no Temporal starter, sets a
  starter that starts nothing for its role change, so its rows stay queued through its
  commit, then runs `drain_queued` itself once that commit has released the lock. A viewer who lost access to a covered task reads live unless the task still qualifies
  as public history under the board rule below.
- **A member of a custom benchmark is added, dropped or repointed.** Since STA-316 an
  insert, delete or `task_id` update on `custom_benchmark_tasks` queues that member's
  family; since STA-441 PR 2 (revision `d9a5b3f82c14`), this applies to every custom
  benchmark (private benchmarks included, dropping STA-316's public/shared filter). That
  replaces `custom_benchmarks._append_members` for every writer: `_rewrite_members`' drop
  and `repoint_members`. A repoint runs its member update before `project_before_locks`, so
  its row projects before the marks and campaigns locks rather than in a commit after them.
  An ordinal-only update queues nothing. The rows are drain-only, as above.
- **An account enters or leaves the admin roles.** Since STA-316 an update of
  `users.role` into or out of `ADMIN_ROLES` (`admin`, `dev`) queues the slot family of every
  run group of each benchmark that account owns, as drain-only rows. An admin reads every task
  version (`visible_to`) and every group that is not owner-only
  (`benchmark_evaluation_access`), so the role decides that owner's private group scope.
  Any other role change queues nothing.
- **An account joins or leaves a shared organization.** Since STA-598 a row added to,
  removed from or moved in `organization_members` queues drain-only rows for that account's
  own benchmarks: each slot family of their run groups of which another account has a
  version in that organization. Membership lets the owner read that version (`visible_to`),
  so a regrade on it counts while they are a member and stops counting when they leave.
  It also queues a family for that account's stored run count (`user:<id>` in
  `canonical_task_viewer_counts`) when a run was retried or regraded on such a version
  and the family is in a run group of a benchmark that is theirs, shared with them or
  published. It also queues each family the organization ran, by a run filed under it or a
  slot of its run groups, because the account's counts gain or lose those runs
  (`20261208_organization_runs.py`). Other families queue nothing, and neither does a
  member's change of role (`20261208_member_access_keys.py`).
- **A benchmark is published, unpublished, archived, owner-changed or deleted.** Since
  STA-441 PR 2 (revision `d9a5b3f82c14`), any `custom_benchmarks` update changing
  `(visibility, archived_at IS NULL, deletion_started_at IS NULL, owner_id)` queues the
  families of both its members (`custom_benchmark_tasks`) and its run-group tasks
  (`run_groups -> run_group_tasks`) across private, shared, and public benchmarks (all jobs).
  Previously only a public-and-live flip (`public_benchmark()`: `visibility = 'public'`,
  `archived_at IS NULL`, `deletion_started_at IS NULL`) queued member families. Until STA-316
  (2026-12-02) only the turn to public did. `public_member()` lets every signed-in account
  read a live published benchmark's members. So a publish adds to what another owner's or
  creator's stored board may count, such as a regrade on a version only the publish makes
  readable, and an unpublish, an archive or a deletion start takes that away. The trigger
  passes a third argument to `queue_score_refresh()` that sets `queued_by_insert` and, since
  STA-316, a fourth that sets `drain_only`, so its rows wait for the drain even for one
  family, the closing ones too. A stored page covering a trial its reader can no longer open
  fails `viewer_may_read_stored_page` (`stored_leaderboard.py`), and the read answers live
  until the drain's mark rebuilds the board. The 20261126 migration queued every member family
  of each benchmark public at the time, as added rows, a one-time repair for boards a past
  publish left stale.
- **A rebuild fails.** `rebuild_benchmark` and `rebuild_dataset` commit each board apart;
  a board that fails keeps its mark (and the other boards clear theirs), and the pass
  reports the failure (`analyze_rebuild.RebuildPass.failed`), so its workflow runs the pass
  again after a wait. A failed step also marks each of its boards that held no mark. The judge pairing usually holds none:
  it runs on its groups' marks, which their steps already cleared, so without this the
  rerun would skip it ("A pass that
  fails", below); before 2026-11-16 the next read or permission pass asked again. A mark clears only if its digest is the one the rebuild
  saw, so a `data` or `definition` mark set during the rebuild survives and runs one more
  pass; scores gathered under it stay as a `score` mark (the mark's own section, below). A
  pass reads marks before definitions, so a mark it saw has its group in the list it builds.
  The workflow also continues as new once its own history passes `HISTORY_BOUND` (1,000 events, added 2026-11-23 after the 2026-11-20 incident), whatever the server suggests, so an ask cannot grow one run without end; its rule and tests are in `temporal-orchestration.md`.

The synchronous test driver `rebuild_all_marked` follows a successful pass's `again`
result. A failed pass leaves its marks pending and the driver moves to the next owner.

`rebuild_benchmark` builds each marked group with `_refresh_group`, which reads the group's
leaderboard as the benchmark owner and selects the trials it counts (`_selection`). It reads
the benchmark's saved groups (its `leaderboard_groups` rows, through `group_owners`) and
leaderboard settings again and rebuilds the group as saved, and calculates the configurations'
cells and names each counted trial's task (`read_cells`, one read of `trial_outcomes`) before
any write, so the write reads no `trial_outcomes` and holds no lock on it. Every read is its own
statement outside a transaction (`reading`, an autocommit session over READ COMMITTED, which gave
each statement its own snapshot already), and the statistics and sectors threads hold no session. Only the write is a
transaction (`_rebuild_step`): it takes the group's advisory lock (taken only in the rebuild),
rereads the marks (`_moved`) and stores nothing only if a mark the pass read is gone (another
pass stored a newer board) or a definition mark is new or has another digest. A group or
settings save that committed during the compute writes a definition mark, so the pass stores
nothing and leaves the mark, `RebuildPass.again` is set, and the next pass builds what was
saved; so a refresh that loaded the benchmark before a save does not store the old definition.
A data mark that arrived meanwhile (a run's end, a removal, a score) does not refuse: the pass
stores what it computed, as it did before the split, and the mark stays, because clearing needs
the digest the pass read, so the next pass builds what the compute missed. A data mark over a
definition mark keeps its `why` and moves the digest, so it refuses too. A score that lands on a
held mark is not owed and does not refuse. A board that takes data marks faster than
its build runs is stored each pass, and one that takes definition marks that fast is not. The judge
pairing, of a benchmark and of a dataset alike, also stores nothing, and the pass is `again`,
when the boards it read (their ids and their trial and run lists) are not those of the saved
groups, or the digest of a part it judged (tasks, cells, the board-wide rest) has moved, once the lock is held (`Computed.fresh`):
a group removed or rebuilt meanwhile leaves no mark on a judge row not yet built. The pairing
leaves out a saved group's board that holds no document yet (a placeholder, or a blank row),
which until 2026-11-26 failed the judge step with a `KeyError`; that board's build is a
marked pass, which runs the judge step again (`_judged_boards`).
<!-- Review finding declined (PR 2802 r4): dated notes are this note's convention on main;
the "timeless language" line is a plugin checklist, not a repo rule. -->
Until 2026-11-23 the lock came first and the reads, the
compute and the write shared one transaction, 90 to 175 s a step on production, so its
ACCESS SHARE locks on `trial_outcomes` kept a Migrate's `ALTER TABLE` (2 s lock timeout,
migration `5e7a1c9d2b4f`) from ever getting its lock. The judge pairing, the stored rounds
(`_read_stored_rounds`, then `_write_stored_rounds`, which also captures and stores the
private `coverage_*` freshness proof from `run_group_freshness.capture_rounds_coverage`
under [ADR-0058](../adrs/adr-0058-custom-benchmark-rounds-freshness.md); one workflow runs an owner's passes
one at a time, so they need no owner lock or mark check; the write key-shares the benchmark
row first, as the deleted-benchmark paragraph says), a dataset's rounds header (below) and a
model setup split the same way.
Deleting a task version needs no rebuild of its own: both
delete paths remove its runs first in their own commit, which marks the boards while
the version's memberships still find them. The SQL in `analyze_queries.py` builds the descriptive
tables, and `analyze_statistics.group_statistics` the inferential ones. A
configuration's `value` for a metric follows the registry row's `config_aggregate`,
either the mean or the median of its task means. Since 2026-12-22 (STA-1224) wall time and
agent time are medians, as the token kinds were (`metric_registry.MEDIAN_KEYS`): one 20-hour
task had put a model's mean minutes above its typical trial, and two cards showed both. A regraded run's
reward, reward dimensions and verifier time come from the regrade the leaderboard counts,
and every other measurement (registry rows not `graded`) from the run itself
(`root_trial_id`), as the leaderboard's usage reads it. Since 2026-11-30 (STA-110) a judge
criterion gets no cell. `stats.regrades`
counts the runs with more than one scored grade, by run, not by the regrade trial; the read
fills it per viewer (see below). Each mean's 95%
interval uses scipy's t quantile (`mean_interval`); a median carries no interval.
A pair row's `delta` is A's mean minus B's, while its wins follow the registry row's
direction: A wins a task by scoring higher on `reward` and by spending less on
`cost_usd` or `wall_seconds`. Statistics run in a worker thread (`asyncio.to_thread`), so other
requests on that API process keep moving.

## A public dataset's group boards

A published dataset (`canonical_dataset_publications`) has a board per saved group
(`leaderboard_groups` rows with `dataset_id`; `services/dataset_groups.py`). Until 2026-10-28
it had one board over its whole community pool; migration `20261028_dataset_group_boards`
deletes those rows (`group_id = dataset_id`) and their pairings, and its downgrade queues
every dataset so the older release's start-up pass stores them again. A group is one of
two kinds:

- **Public**, saved by an admin and read by every signed-in user. Its board is scored as
  no one sees the members (`visible_to(None)`: public tasks only) over
  `community_scope(dataset_id)`, the pool the public leaderboard reads.
- **Custom**, saved by any signed-in user and read only by its creator. Its board is scored
  as the creator sees the members, over `creator_scope`: the community pool plus the
  creator's own run groups on the dataset, each attempt once.

A dataset with no saved public group gets a read-only **All runs** group if a member visible
to `visible_to(None)` has the `team-harness` or `multi-step` tag or explicit runtime steps (STA-1841).
It admits every harness and model. The version range starts at v1 so the pool can include
older indexed runs up to each task's pinned version.
Reads derive the group from current members. Group saves, publication and the rebuild before group
scoring synchronize its `automatic` row under the `dataset-groups` lock followed by `analyze-dataset`.
Saving a public group removes the default. Personal groups can coexist with it.

When a campaign on a Library dataset completes under one digest, `publish_campaign_group`
adds its (harness, version, provider, model) to the **Community** group. It finds the group by
`leaderboard_groups.system_key` so a rename keeps it, or adopts an admin's public group
already named community. A new one spans the dataset's current tasks and versions
and starts from the setups that already have a complete round. Since STA-930 (2026-12-13),
`dataset_groups.read_dataset_groups` looks up member task versions by joining
`selected_family_rows` (one JSONB parameter, matching `leaderboard_model_groups.read_model_settings`),
and `analyze_stats` binds compared families via `selected_family_rows` (`_checked_group`,
`_checked_dataset`) and family sets via `in_arrays` (`_holdings`, `_dataset_holdings`,
`returned_parents`) rather than expanding `sa.tuple_(Task.org, Task.name).in_(...)`, which
overflowed PostgreSQL's `max_stack_depth` (2048 kB) on 7k–22k-task datasets. `analyze_stats` imports
`dataset_groups`, so `publish_campaign_outcome` / campaign reconcile marks the changed group's boards, inside a
savepoint, after the publish returns its id. Group writes serialize on `lock_dataset_groups`,
an advisory lock per dataset, which the sweep takes before the publish and holds through the
marks. A campaign on a Community custom benchmark saves no
group, since that board pools its run groups by membership snapshot.

`_refresh_dataset_group` scores a group with `score_saved_group`, the same `group_page` a
custom benchmark's group page uses, so a dataset group compares one row per model, provider
and effort over every harness version and public round it allows, as a custom group does.
On a version the group lists models for (`harness_models`), it counts only those models,
and the rest show as the "Model not allowed" exclusion (`okf/datasets/custom-benchmarks.md`).
The pool has no run of its own, so each attempt's run group on the board is the dataset id
(`leaderboard_row(round_group=)`), a group has one partition (`""`), and the document stores
no run per trial. `mark_dataset_boards` marks the groups a save or publish changed, under a
per-dataset advisory lock, and `mark_family_boards` marks the groups comparing a changed family
(`task_families` in the saved definition). After synchronizing the default, `rebuild_dataset`
reads groups without taking the group lock. It locks the dataset to write each board in a separate
commit and skips the write when a save marked the group meanwhile (a save writes its definition and
its definition mark in one transaction, so the mark is how the rebuild learns of it; "Marks and
the rebuild", below), and stores over a data mark that arrived. It deletes the boards of groups no longer saved, re-pairs the judge, and stores each
board in `analyze_dataset_stats` keyed by dataset, group and partition, with the publication's
version as `revision`. A dataset group the scorer finds unavailable keeps no board. The judge pairing in
`analyze_dataset_judge_stats` reads the public groups' boards only, so a creator's runs never
reach the pairing every reader sees. A dataset no longer published keeps no board, and both
tables cascade from the publication. The same `_document` builds both kinds. A `BoardSource`
holds the only two differences: the round scope that numbers errored attempts, and whether
each pool is a run. `BOARD_OWNERS` lists each kind of board once: the owners holding a task
family (`_holdings` for custom benchmarks, `_dataset_holdings` for public datasets), how one
owner recalculates, and its tables, Standard's page table first. The refresh, the start-up
pass, `backfill_stored_pages` and the start-up page checks all walk that list, so a new kind
of board is one row.

**The rounds header (2026-11-23).** A dataset's `stored_dataset_rounds` header is a board of
its own: the last table of the dataset row in `BOARD_OWNERS`, after the page table that
`backfill_stored_pages` reads. It is marked by the events that change what the stored
rounds read, whether or not a saved group compares the family: a family event on a
published dataset (`_dataset_boards`, when the event can change a community-pool trial),
and a publish, which marks it `definition`; a group save does not. A marker selects the
header and inserts it only when none exists, so it takes no lock on an existing header.
A drain of metric re-reads (`drain_only` rows that name a job) leaves the header unmarked
when three things hold (STA-1537, 2026-12-24): every row of the family is such a row and was
queued at or after `REREADS_FLAGGED_AT` (07:07Z that day), the projection wrote or deleted no
row of a table in `ROUND_PROJECTED` (`trial_outcomes`; the rounds read no metric value), and
`_settled_headers` finds a published, unmarked header with public rows storing every eligible
trial of those jobs. Each round must carry `workflow_enriched: true` in both its payload
and its public row. The header's `["workflows"]` part must show zero teams, zero
unresolved competitors and no steps. A previous roster or step keeps the header eligible
for refresh even if its last member or score disappeared. A member on any of those trials'
roots or a scored reward containing `/` on any of those trials also forces a refresh.
An older row was flagged by migration `e7b30c5d92f1` for its time alone, so it may
be a change of judge or credential source. The rounds read both from `evaluation_config`, no
projected row shows them, and their digest leaves them out, so only the row their writer
queues marks the rounds. A marked header is marked again, because a pass still running stores
its older reads only over a mark it saw (`_moved`). Any other row in the batch, a moved outcome or a removal marks as
before, and so do a re-read's group boards, judge pairing, setups and benchmark boards, which
this rule does not touch. A re-read on a private job is still a removal (`_removes`) and marks
every holder. `ROUND_FIELDS` lists the columns the scoring and enrichment
queries read outside `ROUND_PROJECTED`, including `trials.agent_name` for the
[team scoring rule](run-outcome-classification.md#team-scoring).
The registry test in `test_reread_rounds.py` checks
those queries against both lists. A dataset with no stored totals gets
none from such a drain (`store_task_totals` stores a whole dataset only when it is marked); it
is read live until the start pass stores them.
A marking pass reads the headers of every pooled dataset in one select
(`_dataset_header_boards`) and makes the missing ones in one insert, so the header adds
two statements to an event's marking, or four with headers missing, however many
datasets, rounds or benchmark holders there are (measured against `f46c0b6237`,
2026-11-24). The rows written grow by one mark per dataset. An event that no saved
group compares adds four statements and one write, or six and two with headers missing,
the same for two datasets or four, because main marked nothing for it (13 statements
and no write on `f46c0b6237`, 17 and 19 here). A scored trial marks a
published dataset's header before any group exists, so a rolled-back campaign publish
leaves that one mark and none of a group board's.

**Team and step data (STA-1841).** Standard and Model Group scorers use included attempts
from ranked and unfinished rows before pagination. Model groups keep separate identities
even when they share a configuration. Dataset rounds use the version chosen for each task,
keeping the other numbered trials in the access check. The round key includes the pool and
round number because one configuration can have different observations in each round.

The scorers read member facts for the counted roots in one batch. Incompatible plans or
mixed launchers give an `unresolved` competitor without a roster. Where members are missing,
a matching frozen roster supplies the plan. A role or label survives when every root agrees
on its public value. A seat shows mixed effort when its levels differ and drift when any
counted root reports drift.

A second batch reads scored reward dimensions containing `/` on the counted grades.
A step needs a matching verifier key in that grade's `step_results`, under the namespace
ingest assigned with `step_namespaces`. A root dimension such as `quality/score` alone
adds no step. Each `step_scores` value averages one `pick_reward` result per grade that
scored that step.
See [Leaderboard filters](zero-display-sync.md#leaderboard-filters) for how the browser
orders step lists from stored pages and REST requests.

The rounds builder labels complete rounds and incomplete rounds with public gaps together.
It stores their facets in the header's `["workflows"]` part in the same commit as the rows,
skipping the part write when its digest matches. Startup marks an unmarked header if the
part is missing or any round lacks the JSON boolean `workflow_enriched: true` in
either `payload` or `public_row`. Live windows with seat maps
include offered team peers in the label calculation. Reads that can serve published
rounds predating the part use stored configurations for those labels.
Stored answers skip both enrichment reads.

For filtered dataset rounds, `_stored_snapshot_query` numbers completed rounds in
`complete_round_order` before filtering. The same SQL predicate selects the page,
counts matches and limits held or nearest progress to matching rounds with public gaps.
Both dataset leaderboard GETs check for the header's `["workflows"]` part before
reading round configurations when a request specifies a competitor kind other than
`all`, a nonempty seat filter or a named step with a minimum or maximum score.
The first workflow builds stored that part without counted step scores. Both GETs
return Building with empty rows if the part is absent or any stored round for that
dataset lacks `workflow_enriched`, even with `include_unscored=true`. The check stops
at the first missing marker and can inspect every round on a rebuilt dataset.
An overall score bound or a step without bounds does not by itself require this check.
The [seat filter rules](../datasets/custom-benchmarks.md#leaderboard-filters) limit
each match to 16 distinct seat lookups. The API checks the decoded byte length
before parsing and counts label keys and choices across those lookups before
building SQL. PostgreSQL receives field choices as text arrays and each predicate's
label choices as one JSON object.

`rebuild_dataset` writes the rows first, before the group boards (`_rebuild_rounds_header`,
the `rounds` lap of the timing line). It scores them (`dataset_rounds_for_store`) with no
transaction open, then one short commit under the dataset's advisory lock
(`write_dataset_rounds`) takes the header row and replaces the rows, and `clear_mark` settles
the mark by its digest, so a mark made while the rows score outlives the pass and the pass
asks another. The commit takes the board's mark row before the header (`_lock_rounds`),
because a score marks the board first and locks the header when it commits. It also needs the
publication row, for the header's foreign-key check, which passes while a score holds that row
`FOR NO KEY UPDATE` (`refresh_publication_run_counts`). Until STA-1287 (2026-12-22) the store
took the header before the mark and the score held the publication `FOR UPDATE`, so the two
could deadlock. The store writes nothing when a mark the step saw is gone or a `definition`
mark moved (`_rebuild_step`), or when the dataset is no longer published. A failed build keeps
the old rows and the mark and reports the pass failed. A family event marks without the
dataset lock, so it does not wait while a build scores. It does wait for a build's short store
commit, which holds the mark row. A publish or group save takes the dataset lock as before, so it waits behind a
header write as it waits behind a group board's store. A NaN cost never gets this far: the
family's projection fails first, for every board, and the queue row stays.
The start-up pass (`backfill_dataset_headers`) creates missing unbuilt headers in one
statement, then marks every unbuilt header without any mark (`stored_at` null, preserving
a going run's held `score` mark) with `data` and asks for their dataset rebuilds in one
commit (`request_rebuilds`, `cause="dataset_header_backfill"`), retrying via `retry_beside`
on error; already-built or already-marked headers are skipped so restarts ask nothing twice.
In a second transaction it brings each built header's `task_modes` up to date (STA-1949),
[ADR-0053](../adrs/adr-0053-stored-dataset-rounds-withdrawal.md) §5, and writes only those that moved.
Since 2026-12-01 (STA-135, 34a PR 3/3), `GET /datasets/{id}/leaderboard` and
`GET /datasets/{id}/leaderboard/snapshot` read exclusively from `stored_dataset_rounds`
and `stored_dataset_round_rows` (`stored_dataset_rounds.stored_dataset_leaderboard`) and
never score trials or write marks on read. Every viewer (visitor or signed-in) receives the
same stored board: one SQL statement anchored on `stored_dataset_rounds` reads header
metadata (`stored_at`, `task_count`), dependency validity over `trial_ids`,
round counts (excluding incomplete rounds whose remaining missing tasks all became
non-public before counting and paging), the completed page, the nearest or `held_round`
incomplete round, and SQL-filtered/SQL-paged public missing tasks (`public_task_clause()`
before `LIMIT`/`OFFSET` plus the filtered count) so concurrent rebuilds cannot tear counts,
rows, or task totals. A dataset with no built header (`stored_at` null), a `definition`
mark, or any stored dependency trial whose task lost public visibility or whose job was
purged answers `building: true` (logged `leaderboard_building`, `reason=missing|definition|revoked`)
with empty items on every lane serving the public dataset Standard leaderboard (both REST
routes, the Benchmarks Library page, which renders `BUILDING_PAGE`, skips the secondary
progress read and does not persist the Building response in the browser cache, and the SE
Analyze tab's public dataset candidate list, which renders signed-in Zero completed rows via
`useDatasetLeaderboardSnapshot` with the same scoped REST reset while keeping run groups under
`analyze-candidates`. That snapshot filters the published header to its completed rows (the live
`datasets.rounds` subscription still carries its incomplete rows) and opens no missing-member,
contributor-name or progress read,
falls back to REST's 1,000-row completed snapshot on sign-out, derived corpus, non-UUID dataset,
disconnect, withdrawal or an unpublished/pre-STA-1019 header, and composes rounds with run groups during
render; a withdrawn round leaves the list, saved selection and launch target even while a
run-group refetch is pending, while eligible run groups stay. Saved selections are pruned only
once both sources are settled and not Building or errored; Building shows only when no
candidate remains. The dataset-rounds snapshot wakes on `leaderboard:<dataset id>` only on REST
fallback when the rebuild commits (live Zero subscribers update directly), while run groups
under `analyze-candidates` keep their own `leaderboard:<dataset id>` wake on every path). A
`data` or held `score` mark whose dependencies remain public keeps
serving the stored rows with `scores_updating: true` until the rebuild updates them. A built
header with neither a mark nor a queue row
is current: each change class the tests drive (a task made private, a review state, a purge,
an owner-only trial, a re-score, a fork return and its undo, a Skill2Env approval, a
publish) queues its family or marks in the writing transaction, and a drain that fails keeps
its queue row for the next pass.
Since 2026-12-16 (STA-1018, ADR-0053, migration `20261216_stored_dataset_round_withdrawal`),
`stored_dataset_rounds` carries a commit-time publication gate (`published`, `withdrawal_seq`,
`gap_task_ids`, `complete_round_count`, `scores_updating`, `scores_stale`) and
`completed_rounds` carries `latest_analysis_id` (serialized per round via `FOR NO KEY UPDATE`).
`UPDATE OF`/`WHEN`-filtered triggers on hot tables (`tasks`, `job_submissions`, `trials`,
`analyze_board_parts`, and `score_refresh_queue` `failed_at`) plus event-scoped triggers on
`task_run_returns` (`UPDATE`/`DELETE`), `draft_revision_runs` (`INSERT`/`UPDATE OF job_id`),
`canonical_dataset_tasks` (`INSERT`/`UPDATE`/`DELETE`), and `score_refresh_queue`
(`INSERT`/`DELETE`) queue ids into `stored_dataset_rounds_pending`; one set-based deferred
trigger (`settle_stored_dataset_rounds()`, `stored_dataset_round_withdrawal.py`) locks every
affected header once per commit in `ORDER BY dataset_id FOR UPDATE` (never writing
`analyze_board_parts`), increments `withdrawal_seq`, flips `published = false` whenever a stored
trial (`r.job_id IS NOT NULL`, keeping `root_of_kept_regrade`), a stored `gap_task_ids` member,
or a direct dataset/definition dependency is revoked, and refreshes `scores_updating` and
`scores_stale` over public tasks only. `_rebuild_rounds_header` captures `withdrawal_seq` before
scoring and skips storing (returning `again=True`) if it advances before the store commit;
`_replace_rows` writes `scores_updating = updating or bool(marks)` and relies on commit-time
mark-delete settlement so marks converted to `SCORE` by `clear_mark` stay `scores_updating=true`.
`marked_owners(owed=True)`, `_rebuild_rounds_header`, and `_backfill_dataset_headers` also
recover unmarked `published = false` headers, and `score_projection._removes()` also treats a
changed job that holds a trial as a removal when the job is private, the trial is owner-only or
the job is linked to a draft, and a job whose last trial went, which its stored `job_outcomes`
row still counts. A job that never showed a trial removes nothing (`_withdraws`). From 2026-12-16
to STA-1533 every job without a trial counted as a removal, so each launch marked its family's
boards and held their owner locks: 306 of 306 one-job, one-task commits of `ge-worker` from 18 to
22 December 2026 marked a board, and 158 of them took over 60 s.
REST `stored_dataset_leaderboard` answers `building: true` (`reason=revoked`) immediately when
`published` is false and logs `stored_dataset_rounds published_parity_mismatch` at `WARNING`
if `_dependencies_revoked_expr()` (now requiring `Trial.job_id IS NOT NULL`) ever disagrees.

Since 2026-11-06 a dataset group's row also holds its Standard page, as a custom benchmark's
does (`analyze_stats._keep_page`, `StoredPage` columns; migration
`20261106_dataset_stored_pages`, which extends the flag triggers). The page is whole, usage
included. `dataset_groups.dataset_group_page` serves it through
`stored_leaderboard.stored_dataset_page` to a reader who reads every covered trial and sees
every covered task (`viewer_reads_dataset_page`, the rule a dataset model setup uses). A
dataset has no run rule because its pool is the same for everyone, and a custom group's page
reaches only its creator (`readable_group`). A reader refused by that rule scores the pool's
folded totals: this rule affects public and custom dataset groups on every lane, and it hides
nothing, since that read shows the reader only the tasks they may see. When a public group's
saved task becomes private, that read returns 404 while the old page awaits its rebuild. Since STA-125
(2026-11-30) a page a build replaced between the two reads answers Building instead of reading live, on
custom Standard, dataset group and model setup pages alike (`answer_from_store`, the one path
all three share), logged `leaderboard_building reason=coverage`; that build's wake re-reads it.

Building group pages and older group pages stored without `workflows` omit it until
rebuilt. The group summary still reports visible task modes. When a Model Groups page
has a saved descriptor, REST derives modes from its competitor counts and steps plus
the viewer’s visible versions of the selected families. It keeps the saved roles and label keys.

Since 2026-12-24 the store's answer to each such read is logged too, as
`leaderboard_store_read kind= owner= answer=` (`store_read`, at INFO, with no account), so a slow
read can be told from its lines, which carry no request id and join to a request by container and
time:

| `answer` | what the reader got |
|---|---|
| `readers` | the page stored for a benchmark's ordinary readers (custom Standard and Model groups) |
| `stored` | the owner's stored page; after `leaderboard_reader_miss`, for a reader their own page missed |
| `viewer` | no stored page: this reader may not see all it covers, or the read names no reader |
| `evidence`, `schema` | no stored page: its evidence parts are damaged, or its schema is older |
| `unstored` | no page is built for this setup (setups only) |

After the last four the caller scores the folded totals or reads live, which `leaderboard_live_read`
names, or for `unstored` answers Building. A Building answer from the store logs its
`leaderboard_building` line alone. A setup row's completion and round-gap reads look at the same
stored page first (`_model_gap_page` in `round_completion.py`), so they log this line too and a count
of it is not a count of page opens. Not logged: a benchmark or dataset with no saved setup, and a
Standard or dataset group read that finds no stored row to answer from (no group named, an older
revision, a dropped partition, a group never built).

Since STA-156 (2026-12-03) a read the store does not answer scores its owner's folded totals
(`folded_evidence`, below) through the same scorer. It reads trial outcomes only by id (the
page's usage); since STA-326 (2026-12-04) a creator's fold checks one stored state row
(`leaderboard_totals_creators`, with no queued drain for that dataset) instead of scanning
that creator's runs via `_private_gaps`:
`stored_leaderboard.benchmark_read_evidence` for a custom benchmark's Standard groups, legacy
groups and setups, `dataset_read_evidence` for a dataset group or setup (the community's rows
for a public one, the creator's for a custom one, the same for every reader). That covers a
reader narrower than a dataset's stored page, a custom group's retained older revision
(`revision=` naming the stored page's own revision reads the store), a read naming no group,
a group or setup with no stored page and no build coming, a dropped partition, a stored page
whose evidence parts are missing or damaged or whose page schema is older, and the custom
benchmark, dataset group and setup previews. Until STA-156 each of these read live, logged
`leaderboard_live_read reason=viewer|revision|preview|no_group|unstored|dropped|evidence|schema|default`.
The API printed none of these lines, nor `leaderboard_building`, until STA-363 (2026-12-04) made
`stored_leaderboard` and `stored_dataset_rounds` log through `info_line`, so a count of them starts
at that release; its root stays at WARNING.
A fold that would be wrong still reads live, logged `leaderboard_live_read kind= owner=
reason=` (`reads_live`). `totals`: the owner has no totals rows (`folded_evidence` returns
None), a creator has no current state row or their dataset has a queued drain in
`score_refresh_queue`, or a creator has no saved custom group or
setup on the dataset, so no drain keeps their rows current (`dataset_read_evidence`).
`viewer`: the reader may not read a trial the fold holds (`trial_set_readable`, the stored
page's rule; a fold holds its last drain's trials, as a page does, so a trial made private
since stays in it until that drain), or a setup read names no reader. Most of these last only
from a deploy until the score worker's start pass stores the owner, or until a drain catches
up; a few stay: a creator's preview with no saved custom group or setup, and a dataset whose
community pool has no attempts while a creator's has some. A custom benchmark reader other than
its owner still reads live, logged `viewer`, on Standard, legacy and setup pages and on their
round gaps: their scope may be narrower than the owner's or hold rows it lacks. Filtering the
owner's totals to a viewer's access was measured no faster and dropped (2026-12-04); STA-363
stores viewer rows, sized from those logs. `GET /custom-benchmarks/{id}/rounds` reads no fold:
its live build logs `rounds_missing` (no stored header), `rounds_viewer` (the stored coverage
excludes the reader) or `rounds_raced` (a covered reader's stored page moved mid-read or failed
validation; the route cannot tell which) since STA-765.

Since STA-156b (2026-12-04) the round-gap helpers, serving a benchmark's Standard round-gap
and completion GETs and the model-group ones on benchmarks and datasets, score the fold when the
stored page does not answer, for a benchmark's owner and for dataset reads. A page that says
updating or stale, or a queued or failed score it counts (`round_completion._fold_answers`: on
a benchmark, every slot a run launched, since a saved group keeps a task the benchmark dropped;
on a dataset, every member family and returned fork, which queues under its own family), reads
live instead, logged `round_gap`, since a fold taken while a run's totals land could offer an
already-covered task. Converting a round into a
campaign reads the settled stored page as a GET does, else live, never the fold; another
reader's live conversion logs `viewer`, so STA-363's counts include it. The `reason=preview` log that preceded a 409 for an unsaved
group is gone too, and the groups summary's fallback, which scores nothing, logs nothing.

Building (2026-11-07, KD2 of the zero-first-reads plan): a mark on any board of the group,
whichever partition the read names (a definition mark, the marked placeholder a save writes,
which is not the default partition, or a blanked group's row, whose partition is `""`),
or a model setup never built, answers an empty page with `building: true` and reads no evidence (`stored_leaderboard.building_page`, logged
`leaderboard_building kind= owner= reason=definition|missing`). A dataset group with no row
at all scores the folded totals. So does a saved custom group with no stored page and no
build coming, as it read live before STA-125: a blank row its last build left (no page, no
parts, no mark) looks like the unmarked placeholder `20261126_heal_holed_group_boards`
inserted for a group never built, so only the scored read can answer it, with the group's page
or its 404, "saved tasks or runs are unavailable; edit the group to choose evidence"
(`leaderboard_groups.GROUP_UNAVAILABLE`), which `group_page` raises before it scores. A
named partition missing from a stored default page the viewer may read is one the group's
last build dropped, so since STA-125 it answers its 404 from the store, "unknown comparison
partition; reload group settings" (`UNKNOWN_PARTITION`). A viewer the stored page is too
wide for (`viewer_may_read_stored_page`) names partitions by their own family aliases
(`leaderboard_groups._visible_aliases`, which a separate-versions partition id hashes), so
their missing partition is scored, which for a reader other than the owner is live, logged `viewer`. A read that finds no row reads the group's
default row first, then its marks, then its own row once more (`stored_leaderboard_page`, STA-148):
a build commits the default page with its partitions, so a build landing between those looks is
served, and a 404 matches one moment of the store. Since STA-188 (2026-12-02) that last look is one
statement over the named row and the default row, so a missing partition is judged against the
default page's coverage stored at that same moment: a rebuild landing after the first default read
that drops the partition and leaves the viewer narrower than its new page is scored, live and
logged `viewer` for a non-owner, where it answered `UNKNOWN_PARTITION`. A row the statement finds is read again with its
score flags first, as every stored row is (`_flagged_row`); one a build drops in between is
scored from the folded totals, since that build's wake has already fired and no build is owed. The first default read still decides whether the group is built.
Once the default page is built, only a mark
that owes a pass now keeps a missing partition Building (`_build_pending(..., owed=True)`): a
going run's held score mark is built at its run's end, so it adds no partition a reader can name
before then, and the partition answers its 404 (STA-148, 2026-12-01; custom Standard pages). A
held mark on a group whose default page was never built still answers Building. A dataset group
read checks only its named partition's own board, so a sibling's held mark never holds it.
The 404 never reaches a viewer whose own owner-only or
draft run the owner cannot see (`viewer_sees_no_extra_run`): the owner's build cannot store
a partition or evidence only that run adds, so that viewer, never the owner, reads live, logged `viewer`. A rebuild that finds a custom group's tasks or runs unavailable
empties its row in place (`_blank_board`) and keeps its `board_id`. A dataset group's or model setup's rebuild still deletes its rows.
The REST board, status and new-trials reads count a row only when it holds a built board or
a mark (`_partition_rows`, `holding`), so a blank row answers "no statistics stored for this
group yet" as no row does, while a marked placeholder still reads Building. This hides the
ranking until
the build lands, on every lane that reads a stored page: custom benchmark Standard and model
pages, dataset group pages and dataset model pages. The page says "Building this leaderboard;
it appears here when the build finishes." and reads its page once more when the owner's
`leaderboard:<benchmark or dataset id>` live subject fires. It fires when the build finishes
(`20261107_live_leaderboard_pages`): when the build clears the board's mark, in the commit
that stores its page, whether or not the page changed, or when it deletes the row because it
stores nothing (a dataset group, a model setup) or blanks it (a custom group left
unavailable), so a Building page then reads again and gets the unavailable answer. Clearing a
blanked row's mark fires the live subject too, and the subject finds the owner through the
kept row. A dataset's rounds header (`stored_dataset_rounds`) is one more owner source
since `20261127_live_rounds_header_built`. A lap that clears the header's mark sends the
subject, and so do deleting the header and writing a held score mark on it
(`mark_family_boards`), as a public job scored in a run still going does. The dataset leaderboard's open page re-reads
then instead of on window focus. A save's
marked placeholder sends nothing. It is an `open_id` kind: any viewer, keyed by a row id their page
already holds, carrying no content, so it shows only that some page of that owner was rebuilt
or that a held score mark was written on its rounds header.
Analyze's row list shows the same message for a Building page, and its active Model rows re-read on
the same subject even before a pending read reports Building. Task QA refuses a Building selection with 409 "This
Analyze group is still building; select evidence once rows appear". A data mark keeps
the page, shown as updating; the write that set the mark asked for the rebuild. On 2026-11-06, 363 published datasets
held 186,495 members with none non-public, so no reader sees a wider page than the stored
one. The start-up pass marks each built board with no page once; the two dataset boards in
production then get theirs from one rebuild each. Since 2026-11-06 Zero carries this table's
page columns (`leaderboards.datasetPage`). Until 2026-11-30 `/sync/authorize` answered a page's
id under the same rules (`readable_group`, then `viewer_reads_dataset_page`, then the board's
mark); since then (STA-74) the query reads the page's stored keys, written from those rules'
stored inputs (`page_keys.py`), and makes no call. A page the replica has not delivered, or
whose keys the viewer does not hold, reads over REST (`okf/architectures/zero-display-sync.md`).

A dataset group's board is calculated again when:

- **A run is scored.** `mark_family_boards` marks, in each dataset with a member in a
  changed family, the groups comparing one that may count the run: a public group and the
  judge pairing only for a trial of the community pool, a custom group only for one its
  creator may read (see "When a board is marked").
- **A group is saved or removed.** The group routes mark that group (a delete drops its
  board and marks the judge pairing) and ask for the rebuild after the commit; a failed
  rebuild does not fail the save.
- **A dataset is published.** `PostgresDatasetPublisher` marks the dataset's boards
  and asks for the rebuild after its commit, and marks the dataset for the round registry
  (`round_registry_marks`), since a release over task rows with no trial queues no family.
- **A trial enters or leaves the public pool.** The score queue's triggers also watch a
  task's `visibility` and `state`, a trial's `owner_only`, and `skill2env_task_origins`
  (`security_approved_at`, on update and delete), so publishing or retracting a task,
  marking a trial owner-only and approving a Skill2Env task's security review each queue
  the family. A task share's insert or delete (`task_shares.task_id`) queues it too, as
  does a benchmark share's insert or delete (`custom_benchmark_shares.benchmark_id`, for
  each member's family), and the drain marks every board kind that holds the family. A share
  adds no trial to a dataset group's board: its scope admits only public tasks' trials and, for a
  custom group, the creator's own runs (`community_scope` and `creator_scope` in
  `dataset_leaderboard.py`), and neither has a share branch. A share can still decide
  whether a custom group is available. The rebuild scores that group as its creator,
  and a group with a member its creator cannot read is unavailable: its leaderboard
  page refuses and its stored board is dropped. An admin can move a published member
  to `shared` (`set_visibility` refuses no dataset member), after which a share
  (`grant_share`) can give the creator read access again, so a grant stores the board
  and a revoke drops it; a grant on a benchmark holding that member (`grant_benchmark`)
  or that benchmark's publish stores it too. Since STA-316 (2026-12-02) its revoke, an
  unpublish, an archive and a deletion start queue the member's family as well. Their rows
  wait for the drain, so the stored row stays until the drain marks the board, and
  `_checked_dataset` (group ownership and trial access, not member access) keeps serving
  it to the creator meanwhile. A public group
  is scored without a viewer, and a read
  without one sees only `benchmark` tasks, so a share does not move it; this comes from
  reading `task_access.py`, and no test covers it.

The reader takes generated approval from `tasks.generated_origin`. D1 mirrors the
existing decision without changing which trials can count. The retained origin
triggers still provide the score queue's notification during this rollout.
On a live published custom benchmark (`is_live_public`), stored boards, pages, rounds, `counted_trials` and folded totals use the signed-in stranger's scope (`shared_group(None)` / `shared_group_scope` plus anchored `shared_job_exists` on non-direct trials, STA-1036..1039) so owner, admin, submitter and ordinary readers share one count. Direct-slot trials on a superseded older version remain counted (`ran_in_slot`), and since STA-1039 the Analyze board names them when "A live published benchmark names its own history" (Rules that hide) holds. `_compared_task_ids` (legacy and saved) and `build_model_setup` normalize stored `task_ids` via `task_access.normalize_public_task_ids` (resolving superseded private task UUIDs via `public_benchmark_family_aliases` and dropping unaliased non-public ids), `_listed_task_ids` and `leaderboard_snapshots` filter members via `task_access.benchmark_member_tasks_query(..., public=True)`, model-setup `_families` resolves superseded private task UUIDs to the current public member UUID, `_page_runs` omits excluded legacy `leaderboard_source_group_id`, `stored_benchmark_rounds` `slot_ids` filter to `public_task()`, `mark_publication_scope_boards` marks setups and boards `DEFINITION` (dropping Zero page keys and forcing live reads until rebuild) and deletes `StoredBenchmarkRounds` on publish (under `project_then_mark`), unpublish, published archive and startup recovery, and `queue_published_nonpublic_benchmarks` re-queues and marks affected already-published benchmarks once at worker start.

The startup recovery commits its drain-only family rows without projecting them inline,
then attempts the queued family drain before marking that benchmark for a publication-scope rebuild.
Failed families stay queued; a later successful projection marks their boards again.

Migration `20261027_public_analyze_boards` queued every scored family, so the first
start-up pass after it stores every public board and rebuilds each custom board with the
trial lists Export reads.

## What is stored

`analyze_group_stats` holds one row per benchmark, group and leaderboard partition:
`trial_ids` and `run_group_ids` (every trial and run the board covers, plus a legacy
group's source run), `board_id` and `computed_at`, its document stored as parts
(see "Stored as parts"), with `page` and `task_ids`. `page` is the
partition's ranked leaderboard page, usage summed, calculated live as the owner
with the same refresh (2026-10-27); `task_ids` are the tasks it names or compares, on a
Standard group row every id in `page.task_keys` among them (2026-11-27). Since
2026-11-19 each row's evidence is a separate shared part named by the page's coverage
version and row identity; the page stores its count and part name. For a partly covered
round after a completed one, the page also stores the mean of that round's scores so its
progress panel updates without loading evidence. Authorized REST reads
join those parts back before returning the same full page. Each
attempt in a page's evidence, ranked row or unranked, carries its stored completion time,
counted or not (2026-11-01). The score worker's start-up pass (`project_queued`, after
`backfill_stored_pages`) runs `analyze_stats.mark_untimed_pages`: it marks every board whose
stored page holds an attempt with no time while its run's root has stored usage, so the next
read rebuilds it. A migration would let the older release take those marks between Migrate
and Deploy; a rebuilt page no longer matches, so each is marked once. The same pass then runs
`mark_roundless_pages` (2026-11-02): it marks every board whose stored page holds a row with
attempts, no complete round and usage counting no attempt, as pages were stored before such a
row summed each covered task's mean. It then runs `mark_pages_missing_row_fields`.
The worker marks pages missing a field in `PAGE_ROW_FIELDS`. It also marks pages, even
empty ones, if `workflow_enriched` is missing, false or null. The three checks share
`_mark_pages`, which reads Standard boards for benchmarks and datasets and each model
setup's stored row in `SETUP_KINDS`. It also dirties affected setups for rebuild. The first
two checks inspect inline evidence; newly split pages were built after those rules and carry
their samples in parts instead. After the pages, `project_queued` also runs
`score_projection.queue_unstarted_receipts`, queueing once each
family whose stored usage still lists a receipt from an execution that never started its agent.
Since 2026-10-28 the row also stores what Zero and the REST reader need without a computation:
`page_orders` (the row order of every sortable column, both directions, built by
`leaderboard_sort.sort_rows`), `named_run_group_ids` (every run of the benchmark the owner
sees, as the page's exclusions count them all, kept current by `_recount_groups`; until
2026-12-24 a group over selected runs named only its counted, unresolved and selected ones),
`task_ids` (the tasks the page compares or names, every id in `page.task_keys` on a
Standard group row, and for non-legacy custom benchmark groups every executed regrade task
version `ran_task_id != slot_task_id` in the owner's evidence, kept current by both
`_refresh_group` and `_recount_groups`, STA-1554),
`page_id` (a UUID of the partition and the sorted trial, run, named-run and task ids it
covers, so changed coverage changes it),
`page_trial_ids` (every trial in the page's `items` and `incomplete` evidence, counted or
not; the page check reads it, falling back to `trial_ids` for an older row, while
`trial_ids` stays the board's counted trials so the board refuses nobody for an uncounted sample),
`group_position` (0 is the first saved group, renumbered by every group save so a reorder
or removal keeps it right), `is_default` (one partition a group), `group_summary` (the group's
entry of the groups summary, calculated as the owner) and `scores_updating` and
`scores_stale`; `page`, `page_orders` and `group_summary` are deferred columns, so the board
read never loads them. A deferred constraint trigger on `score_refresh_queue` (`stored_page_flags`,
`refresh_stored_page_flags()`) keeps the two flags equal to `scores_state` in the
transaction that changes the queue; since revision `c4f8a1d7e2b9` (STA-1026, ADR-0054), both
`refresh_stored_page_flags()` and `refresh_stored_page_mark_flag()` first invoke
`settle_campaign_keys_for_tx(txid_current())` so campaign-key advisory locks always precede
stored-page row locks at commit (`services/stored_page_flags.py`). It fires once per queue row, and both flag functions
probe the queue once per covered task through its family index (an `OFFSET 0` subquery, so
the planner cannot turn the probe into a join). The queue's statistics cannot be trusted
for that choice: it fills and empties all day, so it is analysed while empty with its pages
kept, and the planner then counts one row in it. Joined that way, each firing read every
queued row once per board; on 2026-11-12 a re-key that queued 7,983 rows in one
transaction ran over an hour in production and 17 s on a copy with fresh statistics
(migration `9c4e7a2d5f18`). A refresh updates each partition's row in place,
keeping its `board_id`, and deletes the rows of partitions that vanished; a save whose
rebuild fails keeps the old board and its mark for the next ask. A row stored
before pages or orders has neither until its next refresh, and the worker's start-up pass
(`project_queued`) marks every benchmark holding a built one with no `page_orders`, once
(`backfill_stored_pages`). `GET /custom-benchmarks/{id}/leaderboard` reads `page` for a saved group
(`stored_leaderboard_page`, `custom-benchmarks.md`), `GET .../leaderboard/groups/summary`
reads `group_summary`, and Zero publishes the row's page columns (`zero-display-sync.md`);
all use the viewer check below. These reads, the settings and groups reads and the unsaved
preview take no lock on the benchmark row (2026-11-16), so none waits behind a fork update or
save holding it `FOR UPDATE`. A groups save still takes the row `FOR UPDATE`, so two saves take
turns.
The document keeps no list of the group's other partitions: their runs
and counts are the owner's view, and the page takes partitions from the live
leaderboard. `group.default` marks the partition the leaderboard shows first.
The document's `usage` section is built from its own cells (`usage_totals`). `rounds` holds
each run group's one-round total of cost and of input, cached, output, reasoning and total
tokens: each task's mean summed over the tasks it covered, with that task count. `shared`
holds, for every two run groups and measure, both totals over only the tasks both ran.
Total tokens is input plus output, on the tasks that record both. A round's total sums
the counted runs' own means only. What their earlier attempts spent (`RETRIED`), retried
or since STA-1518 launched again (each configuration's `relaunched`), is stored beside it:
`retried` is each task's earlier spend divided over its counted runs, summed, and `retried_tasks` counts the tasks that had any, one whose earlier attempt
recorded no usage included (16 of 84 on production, 2026-11-02). Each receipt the projector
stores on a run's outcome (`trial_outcomes.usage`), and each relaunched attempt, counts once per run group and task, at
its own `trial_metric_values` row, in one `UNION`. The leaderboard's usage counts the same attempt:
from 2026-11-03 a leaderboard round leaves earlier retried attempts out too
(`agent_receipts.split_receipts`, one definition for both), so Analyze's Per round and a
leaderboard's per-round cost agree and Retries and relaunches per round is where earlier attempts show. On RandomBench (read-only, 2026-11-01)
retries add 81 earlier attempts and $64.02, the leaderboard's $589.22 against the cells'
$525.19 (the leaderboard no longer adds them); the query takes 85 to 334 ms on its 773 trials. A board stored before `usage` or
`compared` has none until it is rebuilt, and the web drops a `usage` whose rounds lack
`retried` the same way (`analyze-board.ts`), as their totals summed retries in. The
worker's start-up pass (`project_queued`) marks every stored board whose `board` part lacks
a section `BOARD_SECTIONS` names, holds a usage round without a field
`USAGE_ROUND_FIELDS` names, a frontier row without one `FRONTIER_FIELDS` names (`complete`,
and since STA-1223 `points`, so each board stored before it is rebuilt once) or a configuration
without a field that `CONFIGURATION_FIELDS` names, or is a group board whose stored page lacks `task_keys` (2026-11-27, 23 group
pages on production, scanned in 1.6 ms), or is a custom or dataset group board whose
stored page lacks `saved_order` (added 2026-11-27; no earlier build wrote it, so each is
rebuilt once), and asks its owner's rebuild, in one commit
(`backfill_board_sections`). Since 2026-12-15 (STA-867), `BOARD_SECTIONS` includes
`full_rounds`, written into `BOARD_PART` so pre-STA-867 group, dataset, and model setup
boards rebuild once; since 2026-12-22 (STA-1232) it includes `written_calls`, which marks a board
built after Tool calls and MCP calls took the counts Tools called lists. A board without the
`tools_by_task` key (`TOOLS_BY_TASK`, STA-1307) is marked only when a run group's tasks have uneven
repeats, read from its Tool calls cells: with even repeats both averages are equal (3 of 32 stored
boards, read-only on production, 2026-12-22). The step check marks a board if its stored
`workflow_modes` contains `multi_step` and it lacks `step_rollups`. A rebuild with declared steps
writes the marker even if no phase rows have arrived yet (STA-1840-C). Since 2026-12-22 (STA-1224)
the same query also marks a board whose stored
`metrics` rows do not call every `MEDIAN_KEYS` measure a median: it holds that measure's mean
as `value`, and no `value` on its sector cells. A rebuilt board names them all, so it is marked once.
Since 2026-12-22 (STA-1225) `BOARD_SECTIONS` includes `tested_leaders`, so a board whose sector
leaders were never tested rebuilds once, and `shuffled_marks` (STA-1281), so a board whose
marks and sector intervals came from a bootstrap does too. Since 2026-12-22 (STA-1392) it includes
`first_view`, which is in the stored `["board"]` part only, so each board stored before it rebuilds
once (the last key added to every board marked 32, production logs, 2026-12-22), and `listed_sectors`
(STA-1409), so a board whose sectors were labelled from counted trials rather than visible listed
members rebuilds once. Since 2026-12-23 (STA-1513) it includes `rounded_ties`, so every board stored
before scores took the rounding tolerance rebuilds once. The
control worker's own start, not this step, asks the refresh (kind `listing`) of each public
listing missing a part's digest or stored under an older shape of the public models, figure precision, complete-rounds rule (`full_rounds` in `public_benchmarks._SHAPE_DIGEST`) or run grouping and cell wording (`LABELS_VERSION`)
(`ask_unsourced_listings`; `okf/datasets/custom-benchmarks.md`), so no older release's
control worker still serving during a deployment can run that pass. On
production (read-only, 2026-11-03) the statistics check matches 17 boards in 50 to 89 ms. It reads group and dataset boards (`analyze_group_stats`,
`analyze_dataset_stats`) and every model setup's board (`SETUP_KINDS`), marking the setup
as `mark_setups` does; a judge board's document never carries `usage`. Until then the
cost cards say the board is being rebuilt. On production (read-only, 2026-11-02) the round
check matches 13 boards (10 group, 2 dataset, 1 model) in 34 to 61 ms warm, and this
branch's split adds back to every stored round's retries-in total (92 rounds on RandomBench's
three boards). On production (read-only, 2026-11-01) the scan finds 15 boards (14 group, 1
dataset; the one judge board is left alone) among 1,854 parts, in about 11 ms warm.
`analyze_judge_stats` holds one row per benchmark, rewritten under a per-benchmark
advisory lock so two groups' commits take turns. The pairing is calculated before the lock,
outside a transaction, and its write is the same short store as a group's (above). Under
that lock the store reads the
benchmark's saved groups again and deletes the rows of any group no longer saved, so a
refresh that loaded the benchmark before a save removed a group keeps no board for it.
It compares every two graders on tasks that share a
`[metadata] case` key (`tasks.case_key`, promoted by the bundle indexer and by
`ge-ingest task-runtime-backfill`, both through `bundles.metadata_case_key`). The column
has no index: a case is read with its task, never looked up, and a B-tree entry would
refuse a case value longer than about 2.7 KB.
A grader is the set of reward dimensions a task records, named by the ones the case's
other graders do not (`recall` against `review`, say); tasks recording the same set are
one grader, and a case with only one grader pairs nothing. Each task of a case lists
those dimensions on the board's task list (`dimensions`, from `analyze_queries.DIMENSIONS`)
as recorded before the measure rule, so a one-case group, whose graders' own dimensions
each sit on one task and leave the cells, still pairs; a task without a case lists none. A task's values stay with the
case of the board that supplied them, and are named by the dimensions recorded on that
board, since two groups may select versions of one family that name different cases or
record different dimensions. Each pair compares the two
graders' overall `reward`. Rows pair on their own id, since each row is a run group:
two rows of one group stay two even when model, agent CLI and effort match, and the same
row on two boards pairs whichever agent its first sample names. Across groups each cell
comes from the board counting the most trials for it, a tie going to the first board in
group and partition order. Only values present on
both sides (same row and case) reach the statistics, and the row's `trial_ids`
and `run_group_ids` are those of the boards they came from, so a board the pairing never
reads gates no other board's read. The document lists `pairs`: each names its graders
`a` and `b` and holds every configuration's two means, the case points, and Pearson,
Spearman and Kendall agreement over configurations (from three) and over cases (from
five).

The document holds the group and partition, the configurations (on a model setup's board each also
names its saved group, `name` and `group_id`), the metric registry
rows (`STORED_METRICS`, then the row `metric_row` gives each recorded reward or criteria
dimension the board stores), per-configuration-and-task cells, `compared` (the run groups the
field statistics compare and how many tasks they all share, from `compared_set`), per-task field
summaries over those run groups on those tasks,
the covered tasks (`task`, the `org/name` key every cell and statistic uses, with
`org`, `name` and `case`), and `stats`: per-configuration means, pass rates at 0.3, 0.5
and 0.7, pass@k and pass^k when tasks repeat, paired comparisons with Holm-adjusted p,
an omnibus test (the card's verdict says whether the Friedman test and the ANOVA agree, or that one could not be computed, and
names up to three pairs that hold after the Holm adjustment, or says none does), rank intervals and tiers, task discrimination and a Rasch
fit. Since 2026-11-03 a task's discrimination is stored as none when
it is saturated or its scores do not vary (sd under 1e-9) and carries `discrimination_significant`
(Benjamini-Hochberg across tasks over `_correlation_p`).
Since 2026-12-23 (STA-1513) a score that misses a line by float rounding, up to 1e-9 (`FLAT`), counts as on it
(`reaches`): on Share of tasks at or above τ, on the pass lines of the pass rate, pass@k and pass^k, and on a saturated task's
mean (0.9 and 0.1) and spread (0.05). Two scores that close are a tie: `pair` counts neither a win
nor a loss, and the Friedman test, the rank intervals, the ranks and tier order, two graders' Spearman
and Kendall, and a sector's `tau` rank them as one level (`levels`). A task whose repeats spread that little stores no `snr`.
On the 14 boards with data that day, five stored Coverage figures were one task too low, and recomputing from
the saved rewards changed no pass rate, tier or saturated task.
`_correlation_p` counts every ordering of the groups exactly up to seven groups (5,040 orderings); with
more it takes the t test on r, raised to the share of orderings that leave a tied
row unchanged, doubled for a symmetric row that one ordering mirrors (r = -1), as the test is two-sided.
A plain t test reads two five-group rows scored 1, 1, 0, 0, 0 alike as p = 0, where 12 of
the 120 orderings give that pattern. The rank intervals' 4,000 resamples
are drawn as one array from the fixed seed and ranked along an axis, which gives the stream and
ranks the one-resample loop gave (`_field` 0.098 s, now 0.018 s). A pair whose differences are all equal and non-zero (spread under
1e-9, so float noise counts) stores `p_t` none and joins its Holm family, the tiers and the comparison
verdicts (`comparison_verdicts._measure_rows`) with its exact sign test p (`family_p`: 2 / 2**n), so it
decides from six tasks up, and the Gap card's explanation names that test; `irt_ability` carries each group's
`tasks`, the scored tasks that place it, and `se`, the standard error of the group's distance from
the average of all fitted groups, from the full inverse Hessian (`rasch`). Before STA-1231 (2026-12-22) `se` was the
ability's own error, which also held the scale's zero point that every group shares. A board with one
fitted group stores no `se`, and the card draws its ability with no bar. `irt_difficulty` keeps each difficulty's own error.
STA-110 (2026-11-30) removed these statistics with the board cards they fed: the task correlation
matrix (`task_corr`) and its duplicate-pair marks (`task_corr_marks`, built by `_pairs_correlation_p`,
`_pair_shares` and `_duplicate_marks`), length bias (`length_bias`, and the `JUDGED` trial query that fed
it), `stable_solve`, each configuration's repeat and tail measures (`run_sd`, `best_minus_mean`, `icc`,
`effective_attempts`, `stable_share`, `cvar20`, `cvar20_flat`, `action_consistency`,
`resource_consistency`), the `consistency`, `mixed_share`, `luck` and `retry_gain` of each configuration's
`pass` lines, and the Wilcoxon, McNemar and normalized-gain columns of `pairs`. It also removed the board's
`repeats` section and `usage.shared`, the per-pair shared-task totals. On origin/main's eleven parity
fixtures, both builds wrote the same value for every key the new one keeps. The STA-110
migration (`20261201_sta110_board_cleanup`) deleted these fields from every stored
`["board"]` part and re-digested each changed part by md5. The app digests by sha256, so a
board's next store rewrites each such part once.
On a legacy model setup's board built before STA-867 (without `full_rounds`, 2026-11-02),
`compared_set` received every model group with attempts, complete or not, as its complete set,
and `setName` in `board-model.ts` named them "model groups with attempts" with captions opening
"Over N model groups with attempts on M shared tasks" and `All compared` as the preset.
Since STA-867 (2026-12-15), rebuilt `full_rounds: true` boards omit incomplete model groups in
`_selection`, `compared_set` returns only complete groups over their shared reward tasks with no
fallback (`analyze_statistics.py`), and `setName`/presets use complete-group wording and
`All complete` (legacy boards without `full_rounds` retain their truthful legacy wording).
The web reads the board's `compared` set; on a board stored before that set existed it reads each
configuration's `compared`, and on an older board `complete`. Migration `e4a9c7d21f58` marked
historical model setups so owner rebuilds stored their compared set (a definition mark stays one).
Each configuration also lists `trial_ids`, every trial the board counts for that run
group, its errored attempts included and, since STA-1226, the attempts a retry replaced, which
`replaced` names again (sorted, `[]` for none). `relaunched` names in the same way the errored
attempts launched again as a new run (STA-1518). A board stored without either is rebuilt once
by `backfill_board_sections` (`CONFIGURATION_FIELDS`; for `replaced`, 14 boards on production,
read-only, 2026-12-22). A custom board adds `trial_runs`, the run and job of
each of those trials, since a trial-set read returns no lineage; a public board has none.
Gap intervals and the smallest detectable gap use the paired t distribution. `pair` computes both
at 95%, and `match_holm` restates them for a pair in the Holm family (STA-1231, 2026-12-22): at 5%
divided by `p_holm / p_t`, the multiplier behind the pair's final adjusted p (never under 1, and the family's
size where `p_t` underflowed to 0), so the interval excludes
zero exactly when `p_holm` is under 0.05. The pair's own rank would not do, since Holm can hold a pair back
behind an earlier one. A pair with no `p_t` (equal non-zero differences) stores no interval and no
detectable gap, in the family or not. Any other pair outside the family keeps its 95% interval. The run comparison verdicts call
`pair` themselves and store the 95% interval, and `match_holm` restates it when a row is read
(`comparison_verdict_reads._read`; STA-1236). On
RandomBench's 16-group board of 2026-12-22, 21 of 120 pairs had a 95% interval excluding zero beside a
Holm p of 0.05 or more. The document's `matched_intervals: true` marks a board built
with both rules. It is in `BOARD_SECTIONS`, so `backfill_board_sections` has every group, dataset and model setup
board without it rebuilt once, and until then the web keeps the older wording for that board (`isMatched`).
Since STA-121 (ADR-0035) the registry's `ttft_p50_ms` and `ttft_p90_ms` rows (Efficiency and cost,
unit `milliseconds`, lower is better, median across tasks) hold each trial's median and 90th
percentile first-token delay from `gateway_ttft`, as `platform-gateway.md` describes. A trial has a
gateway value when its job has a gateway route and at least one placed streamed call to the route's
model. Since 2026-12-23 (STA-966) any other trial uses the pair its trace projection holds from the
session its CLI saved (`session_ttft`: Codex, Claude Code, Grok Build and Antigravity), and a trial
with neither shows neither row. Each value is complete, as the board reads only complete values, even
when a session timed only some calls: Claude Code times only those that open with thinking.
PostgreSQL assigns timed calls using the trial and session rules, then returns both exact percentiles per trial. A qualifying insert or
backfill update queues a refresh for the routed job in each affected family. Since 2026-12-24 that
refresh waits in the score drain behind people's changes, on every lane, so a new run's first-token
rows can appear later than its grades, which do not wait behind re-reads. The projector
startup pass also marks previously projected trials with retained samples and missing TTFT. Text and
upright chart labels use milliseconds below 1,000 ms and seconds from 1,000 ms. A score rebuild
covering the trial after its call records are deleted, on the owner's request or at expiry, stores
the session's pair, or none when the session has none. Without either, both rows are hidden for the
trial on every lane.

During an extractor upgrade, rescoring a job lineage or task family keeps
[compatible trace figures](../adrs/adr-0035-gateway-ttft-read-time-attribution.md#extractor-upgrades)
on every lane. When the worker replaces a projection, the score drain recomputes the affected
measures and marks the boards that may count them (STA-1538).

A grader's reward dimension (`reward:<dimension>`, `metric_registry.REWARD_PREFIX`) is stored
only when some run group has it on two or more tasks, or on every task the board covers. A key
graded on a single case, such as each of APEX's `reward:ver_*` rubric items, compares no run
groups across tasks. `analyze_queries.BASE` applies the rule, so cells, tables and statistics
all leave the key out, on custom and public boards alike. The per-trial `reward:*` values stay
because `DIMENSIONS` reads them to name each case's graders for Grader agreement. Until
2026-11-30 (STA-110) the rule also covered the `criteria_passed:`, `criteria_scored:` and
`criteria_pass:` dimensions and each `judge:` criterion, and a `Rubric` group held
`criterion_pass_fraction` and `criterion_all_pass`. No card read them, so the projector and
the board compute and store none. The STA-110 migration deleted the stored ones
from the `cells` and `task_field` parts, from the `["board"]` part's `configs`, `metrics` and
`metric_field` rows, and from `analyze_board_cells` and `trial_metric_values`.
Wherever the board prints a p-value inline beside another number, it is written `p = x`, or `p < 0.001` below the printed precision.
For example, the omnibus card shows `χ² = 13.839, p = 0.031`, never a dot that reads as times.

## Leaderboard totals (STA-125, 2026-11-30; STA-136, 2026-12-01)

The database-free totals tests check stored-owner and creator gaps, that no owners or no
creator names read and write nothing, and continue after an owner fails while retaining the
first failure.

<!-- Review finding declined (PR 3077): dated notes are this note's convention on main;
the "timeless language" line is a plugin checklist, not a repo rule. -->

`leaderboard_task_totals` holds one row per owner (`owner_kind` `benchmark` or `dataset`,
`owner_id`, and `creator`: a dataset creator's user id for that creator's own pool, `''` for
the owner's scope), round pool, configuration digest and task family (`task_key`, the slot's
`org/name`). Each row has the configuration's round document (`config`), `attempts` and
`successes` over the kept attempts, and one array entry per eligible attempt in sample order:
`rewards`, `solved`, `trial_ids`, `root_trial_ids`, the sample order key (`order_started_at`,
`root_agent_job_ids`, `root_finished_at`), the slot task (`task_ids`), the task that ran and
its family, version and digest (`ran_task_ids`, `task_orgs`, `family_names`,
`executed_versions`, `task_digests`, `task_names`), `job_ids` and `judges`. An attempt is
kept as `leaderboard_scoring.ranked_samples` ranks it, the earliest of each run root by
`(sample_rank, match_order)`, but in each slot family: a returned fork's trial fills its own
and its parent's slot (`run_visibility.run_family`), and a whole-owner read keeps what a
family-narrowed rewrite keeps. `totals_select` counts them in the grouping that builds the
arrays: until 2026-12-24 it joined two groupings, and Postgres could rerun one of them for
each row of the other (18.6 s of a 40.4 s read of 177 families in production).

`leaderboard_totals.stored_evidence` folds rows back into the attempts they hold, renumbered
in sample order (trial id breaks a tie, which the live order leaves open), with every
`group_evidence` column a reader reads; `UNREAD_EVIDENCE` names the six it does not keep
(`credential_source`, `contributor_user_id`, `is_outdated`, `finished_at`, `round_number`,
`task_version`). The fold returns no `task_key`, which `classify_executions` adds. A test
checks that a fold has every `group_evidence` column a reader reads, and another reads the
compiled SQL: each array unnests back into the column it was written from, in one order, and
a judge is read at its 0-based position. With no test database since STA-107, no test runs
the fold's SQL.

Since STA-155 (2026-12-03) the builds read the table. `leaderboard_totals.folded_evidence`
gives an owner's stored rows as `group_evidence` would: a creator's row for a family where
one exists, else the community's (anti-joined on `task_key`). It returns None while the
owner's own scope is unstored (`stored_owners`: no rows, or a row below `WRITER_VERSION`, see
below), and that build reads live. Since STA-326 (2026-12-04) a creator's synced state lives
in `leaderboard_totals_creators` (`dataset_id`, `creator`, `writer_version`, `updated_at`; no
FK, matching `leaderboard_task_totals`; Zero does not publish it). `folded_evidence` checks
`stored_creators(session, [owner], require_drained=True)`: one PK lookup at
`CREATOR_WRITER_VERSION` (1) or later plus `NOT EXISTS` over `score_refresh_queue` for any
member family or returned fork of the dataset, so a new creator, a failed sync, or a private
trial landing in a new family between drains reads live instead of folding stale community
numbers. Until STA-326 it ran `_private_gaps` (`trial_outcomes` joined to `trials`) on every
fold. The benchmark group build
(`analyze_stats._refresh_group`, legacy and comparison groups), the dataset group build
(`_refresh_dataset_group`, a custom group as its creator) and the setup build
(`leaderboard_model_groups.build_model_group_settings`, a dataset's custom setup as its
creator) pass it as `evidence`. The legacy matcher (`custom_benchmark_leaderboard.
_matching_samples`) takes `task_digest`, `job_id`, `task_name` and `ran_task_id` from the
evidence instead of joining `trials`, and drops the fold's `executed_version`: the private
scope numbers every version as one, live evidence carries none, and the scorer would report
it. Since STA-156 the GET reads fold too (above), and the statistics inputs, `_failed_attempts`,
rounds, judge and campaign reads stay live. A 3-config, 6-task and a 10-config,
33-task seed built every stored row identically live and folded (legacy, comparison
combined and separate, benchmark setup, dataset public and custom groups and setups).

The score drain writes the table in the projection's commit
(`score_projection._project_and_mark`, `leaderboard_totals.store_task_totals`). Each call
takes the owners `mark_family_boards` returned, the held score's owners included, each with
its families, and the families it scores; a plan that marks nothing, such as a launch,
scores none, since it changed no evidence and the drain locked none of its holders. It reads
`analyze_stats.returned_parents` once over all of them, so an owner's filled families are its
own plus the parent of each returned fork of them. Since STA-155 every holder of a scored
family whose owner lock the drain holds (`lock_order.held_owners` over each board kind's
`holdings`) and that already has rows gets that family rewritten too, even when the score
marks none of its boards, such as a benchmark holding it only through its member list. One
that began holding it after those locks were taken holds no attempt of it yet, and an
unstored one reads live until it is stored whole, so neither is stored here. Each custom group or setup creator on a
dataset among the owners or holding one of those families (`with_creators`) is rewritten over
only the families their dataset asks (`leaderboard_totals._store_creators`): a creator's own
run marks no board where no group of theirs compares the family, yet their pool counts it.
The drain has locked every dataset holding the family. An owner with rows has its filled
families' rows cleared in one delete and inserted again in one statement, its scope read once
(`leaderboard_totals.owner_scope`) and narrowed to those families' slots before rounds are
numbered (`leaderboard_totals.family_slots`). An owner with no rows yet is stored whole.
Since STA-254 (2026-12-02) a creator keeps rows only for the families where their pool
differs from the community's, those holding an eligible, unpurged member trial of a run they
launched on the dataset that is not public (`dataset_leaderboard.creator_private_families`);
each such row is their whole pool for that family. Since STA-326 `_store_creators` splits
creators by `stored_creators`: synced creators have only their dataset's asked families read
via `leaderboard_totals.private_families`, dropped in one statement keyed by (dataset,
family), reinserted only where private, and their state row refreshed; any unstored creator
has all of their prior creator rows deleted and all of their private families freshly written
(`_sync_unstored_creators`, upserting `leaderboard_totals_creators`) under the dataset lock
the drain already holds, so a score stores the community pool once however many creators the
dataset has.
A reader folds a creator's row for a family, else the community row (`folded_evidence`, above). The evidence is `group_evidence` over a benchmark's private group scope
as its owner reads it, a dataset's community pool, or a creator's `creator_scope`, joined to
`trial_outcomes` for the sample order key and to the slot task for `task_key`
(`keyed_evidence`). So a regrade that changes the kept attempt, a removal and a fork's round
land as a full read counts them. Rows are keyed by the slot's family, as the boards count a
fork's round in its parent's slot. The drain line times this step as `totals_ms`, which
`marks_ms` leaves out. A benchmark or owner gone since leaves no rows for the families it
scores, and one whose owner left keeps the rows of families not scored since. Since STA-148
(2026-12-01) the drain's skip paths (`score_projection.skip_unscored`, `_mark_skipped`)
rewrite the same rows over only the skipped families each owner holds: `mark_family_boards`
returns each owner it marks with those families from its locked holdings read, and since
STA-188 (2026-12-02) one call takes that whole mapping and the skipped families, so a family
whose last trial went keeps none. A benchmark's hard delete
(`benchmark_deletion.delete_benchmark`) removes its rows in the commit that removes the
benchmark, since the table keeps no foreign key to either owner kind. It then takes the
benchmark's owner lock and removes them again: a drain that held that lock across the delete
committed rows the delete could not see, and a drain after it finds no run groups to read.
Zero does not publish the table.

Each process's start pass (`score_projection._repair_stored`, after its other backfills
and before the queue) runs
`leaderboard_totals.backfill_task_totals`: of the owners holding a row in any of its kind's
board tables, each unstored one (`stored_owners`) that has an attempt to store, or rows of an
older version to replace, is stored whole, and each creator on those
datasets missing from `stored_creators` has their creator rows replaced from their private
families and recorded in `leaderboard_totals_creators` (`_store_gap` ->
`_sync_unstored_creators`, even when the creator holds no private family), skipping already-synced
creators without scanning trials. Each
owner is done in its own commit under the owner lock the drain takes
(`lock_order.lock_owners`), its stored state re-checked under that lock. Two starts or a start and a drain therefore store an owner once, and a crash
leaves the rest for the next start. Every published dataset has a rounds header row by then
(`backfill_dataset_headers` runs first). A benchmark with no board row yet is skipped, and is
stored whole once a drain's `mark_family_boards` returns it (a setup or a `/rounds` change).
One read per kind finds the owners with an attempt (`_storable`, `BoardOwner.attempted`; since
2026-12-24). An owner without one keeps no totals row, so before that each start picked it
again, read it whole and stored nothing (a start that day picked 399 owners in 49 s). Its
first qualifying attempt lets the next start pick it unless a drain has stored it.
`attempted` requires an eligible outcome from an unpurged Harbor run. For a dataset,
the trial must pass `public_task_trial_clause` and match a member through `_member_trials`.
For a benchmark, the outcome's root agent job must belong to one of its run groups.
If the benchmark is public, unarchived and not being deleted, the group must pass
`shared_group(None)`, which excludes owner-only groups, groups with draft revisions
and groups containing an unapproved generated task. Otherwise, an owner-only group
qualifies only if the benchmark owner submitted it. The full read leaves out more,
for example a regrade whose
first run is outside the owner, and on a benchmark a regrade that crosses a private version, a
run its owner may not read, a task or version that is not one of the run's slots, and every run
once the owner's account is gone. An owner with only such attempts is still picked at each
start and stores nothing.
A failure is logged per owner and the pass goes on; it logs
`leaderboard totals backfill owners= stored= ms=`, the owners and creators it picked and how
many of them it stored, then raises the first failure, so
`project_queued` arms one retry of its repairs, which stores only the owners still unstored. The
migration to these columns empties the table, which nothing read, so the first start pass
after it refills every owner with an attempt. STA-254's migration (`20261202_leaderboard_totals_sparse_creators`)
deletes every creator row, so the next start pass stores only their private families. Its
downgrade deletes them again, since the older start pass takes any creator with rows as
stored and stores only rowless ones whole. STA-326's migration
(`20261204_leaderboard_totals_creators`) creates `leaderboard_totals_creators` empty and
installs `AFTER DELETE` triggers on `leaderboard_groups`, `leaderboard_model_settings`
(`drop_gone_creator_totals_state`, clearing a creator's state row when their last custom group
or setup is deleted) and `leaderboard_task_totals` (`drop_deleted_creator_totals_state`,
clearing a creator's state row whenever their dataset totals rows are deleted, so an older
pod's `unstore_new_creator` or drain during a rolling deploy cannot leave a surviving state
row behind); new pods re-upsert the state row after replacing rows in the same transaction,
and the downgrade drops the triggers, functions, and table. The lists these reads, upserts and deletes
take (creators, families, owners, (dataset, family) pairs) each bind one array per column
(`db.base.in_arrays` or `unnest`), so a pass over many stays under asyncpg's 32767-parameter limit.
Since STA-155 each row carries `writer_version`. This code writes
`leaderboard_totals.WRITER_VERSION` (3), and `stored_owners` takes an owner as stored only when
none of its rows is below it, so an owner holding a row an older writer left reads live until
the start pass or a drain stores it whole. Pods on code from before the column leave its
default, 1: their drain skips a score's unmarked holders, so rows they write between the
migration and the deploy (a gap `DEPLOY_PAUSED` leaves open) can be stale, and a build folding
them would show a wrong number. Rows at 2 read as unstored too. STA-155's release swapped the
API before the worker, and the API projects a single family inline, so for a few minutes that
code stored owners whole at 2 while the older worker still skipped them as unmarked holders.
The start pass after the bump to 3 stores every owner once more. A container still stopping in
that release can write a row at 2 after it, which leaves that owner reading live until a later
drain or start pass stores it whole.
STA-155's migration (`20261203_leaderboard_totals_writer_version`) adds the column at 1 for
every existing row, so the first start pass on this code stores every
owner whole again, datasets included. Rows stored before it could be stale too: a score left
an unmarked holder's rows alone, and before STA-316 an unpublish, archive, share revoke,
member drop or admin-role change queued no family. The version replaces the earlier delete of
every benchmark row, which it makes redundant. Only owners' own scopes are checked: a
creator's rows are kept by their dataset's drain, which older pods run too, since every
holding dataset is marked. Its downgrade drops the column.

Since STA-255 (2026-12-02) a creator is stored when they become one, and since STA-254 only
their private families. A custom group
(`dataset_groups.create_dataset_group`) or a dataset's new custom setup
(`leaderboard_model_groups.write_model_settings`) that is the creator's only one on the
dataset calls `leaderboard_totals.unstore_new_creator` in the save's transaction, after its
flush: under the dataset's owner lock it deletes that creator's totals rows and
`leaderboard_totals_creators` state row, left from an earlier
spell as a creator, so the store never takes them for current. The save adds one count
and those deletes. The count reads the creator's custom rows `FOR KEY SHARE`, so a delete of
their last group or setup still uncommitted in another save is waited out and skipped, never
counted as a second row that would keep the old rows; the drain's `dirty` mark on a setup, a
non-key update, does not wait on it. Two overlapping first saves both delete, and
each one's rebuild stores the rows again. The store runs after the commit, as the dataset
board rebuild's first step, before the rounds header and the group boards, so the boards that
pass builds read the new rows (`analyze_stats._rebuild_creator_totals`, the pass's `totals`
lap): `store_new_creators` checks `stored_creators` once for the dataset's creators, then
syncs each unstored creator through the backfill's loop (its own commit, the owner lock, the
state re-check under it), so a creator a drain synced first is not synced again, a creator
with no private trial still receives their state row, and the dataset's community
pool is left to the drain. With no new creator, the step reads only `with_creators` and
`leaderboard_totals_creators` with no trial scan. A failed creator fails the pass after the rest, logged as
step `totals`, and the workflow reruns it; a crash is recovered by the next start pass.
Between the save and that step a new creator has no state row, so
a build or read reads that creator live until the step commits (`folded_evidence`). Deleting a
creator's last custom group or setup triggers `drop_gone_creator_totals_state` to drop their
state row in PostgreSQL (covering both old and new pods during rollout), while keeping their
totals rows (every reader names owners through `with_creators`, which no longer lists them,
and their return replaces both). A benchmark is not stored when created, since it
gains attempts only through its own run groups, whose scoring drains it and stores it whole;
a dataset's community pool fills through publishing, which drains its families.

Since STA-878a (2026-12-16) `benchmark_reader_totals` builds a custom benchmark's totals as its
ordinary readers read them and compares them with the owner's stored rows
([ADR-0056](../adrs/adr-0056-benchmark-reader-totals.md)). No GET, Zero publication or
permission reads what it builds yet, so a reader other than the owner still reads live (above). `leaderboard_groups.reader_group_scope` reads with no account
and passes the benchmark to `shared_group` at every group join and to `task_access.visible_to`
for newer task versions, so a private benchmark's committed, approved groups are open to it.
The campaign comparison keeps `shared_group_scope`, which opens a published benchmark's groups
only. `reader_totals` totals that scope through `leaderboard_totals.scope_totals`, the same
build `store_owner_totals` runs, and its rows carry `creator = 'audience:ordinary'`.
`reader_replacement` reads the owner's stored rows (`creator = ''`) for the same families, and
`family_replacement` compares the two per `task_key`, over the families named and every family
either side holds, on every column but `owner_kind`, `owner_id`, `creator` and
`writer_version`, each value with its type. A family that differs in any row is replaced whole
by the readers' rows, by none when they hold none; an equal one keeps the owner's rows.

Since STA-878b (2026-12-16) the score drain and the start pass store those replacements.
`leaderboard_totals_audiences` has one row per `benchmark_id` and `audience`.

- **The owner's generation.** Audience `''` holds it. Statement triggers on
  `leaderboard_task_totals` (`raise_benchmark_owner_generation`) add 1 for each INSERT, UPDATE
  or DELETE that touches a benchmark's `creator = ''` rows, whichever pod wrote it. A TRUNCATE
  deletes every audience row (`drop_truncated_totals_audiences`).
- **The manifest.** The `audience:ordinary` row holds its own generation, the owner generation
  it was built on, the families compared, the replaced keys with their row counts, and
  `writer_version`.
- **The drain.** `store_task_totals` reads each benchmark holder's state before its owner rows
  move. After them, it writes the readers in one savepoint per benchmark: whole when the owner
  was rewritten whole, or when the readers were uncovered and the owner was rewritten; only the
  drain's families when the readers were covered; and not at all for a holder that was neither
  covered nor rewritten.
- **One write.** `store_reader_totals` deletes the readers' rows for the compared keys (all of
  them when whole), inserts the differing families' rows, and upserts the manifest on the
  owner's current generation. A benchmark that is gone keeps no reader row and no audience row.
- **A failed write.** It is logged `leaderboard reader totals failed benchmark=<id>
  type=<exception> error=<message>`, and the owner's writes commit. The drain stamps that
  manifest on generation -1, which no owner generation equals, so the readers read as uncovered.
  It does the same for a holder it left unwritten because its state could not be read. The stamp
  is outside any reader savepoint, so a failed stamp fails the drain's step for that family,
  which rolls back its owner and reader writes together and keeps its queue rows for the next
  change. The next drain that rewrites the owner, or the start pass, repairs it.
- **The start pass.** `backfill_reader_totals` runs after `backfill_task_totals`. It stores each
  uncovered benchmark whole, under its owner lock and in its own commit, and logs
  `leaderboard reader totals backfill benchmarks=<n> stored=<n> ms=<n>`.
- **Deletion.** Deleting a benchmark deletes its audience rows right after its totals, both in
  the deletion transaction and in the post-commit re-drop.

Since STA-878c (2026-12-16) a change the drain never sees still reaches the readers, as debt
(`services/reader_changes.py`, ADR-0056 decision 9).

- **Capture.** Each table the readers' scope reads has its own `capture_reader_change_<table>()`
  trigger function, with no dynamic SQL. An update runs it per row, only when a compared column
  changed (the score queue compares its whole row; `trial_outcomes` also lists its columns in
  `UPDATE OF`, ADR-0056 decision 9); an insert or a delete runs it per statement and returns on
  no rows. Each call appends one `reader_change_asks` row naming its rows' benchmarks, run
  groups, task families and configuration digests, and sends `queue:reader-changes`. A TRUNCATE
  appends an `everything` ask. A score queue row's insert, dequeue or failure asks for its
  family, so the drain's own writes arrive through the queue. A task's `generated_origin` change
  also asks by every `run_group_tasks` group the task is in, because one unapproved member hides
  its whole group (`unapproved_group`). That lookup scans `run_group_tasks`, which has no
  `task_id` index.
- **Routing.** The control worker's `reader_change_asks` consumer reads every ask and inserts a
  `reader_change_debts` row for each benchmark the ask can move. In the same commit it deletes
  exactly the asks it read and asks those benchmarks' rebuilds. A group reaches its benchmark now
  and every manifest whose `group_ids` hold it. A family reaches its holders (`_holdings`, with
  the families a returned fork counts under and the forks returned to it, which every account
  reads while it does) and every manifest whose `held_families` hold it. A digest reaches each
  benchmark with totals in that configuration, and `everything` reaches every benchmark. A
  family's debt names its families; any other debt is whole.
- **The reader step.** `rebuild_benchmark` calls `store_reader_debt` after rounds. It
  reads the debt under the owner lock and rewrites the answer, narrowed to the debts' families
  when every debt names some and the answer is covered, otherwise whole. One statement reads the
  readers' totals of all those families (`leaderboard_totals.scope_totals`): with one per family,
  a trace re-read that left 177 owed held the owner lock for about 859 s, and a drain commit
  waited 857 s (2026-12-24). It then deletes exactly the debt it read, in the same commit. A
  failure keeps the debt and fails the pass, which the workflow reruns, and `ask_owed_rebuilds`
  starts every benchmark with debt at the start pass.
- **Dependencies.** Each manifest stores `group_ids`, the benchmark's run groups, and
  `held_families`, the families it holds by member or slot, every family a fork return ties to
  one (the forks returned to it and a held fork's parent, both from
  `analyze_stats.returned_pairs`), and the families its answer holds. A change whose old side no
  longer joins still reaches the answer that read it, and `reader_fresh` sees a change to a held
  fork's parent. `READER_WRITER_VERSION` is 2, so a version-1 manifest is uncovered and the start
  pass rewrites each one once.
- **Freshness.** `reader_fresh(benchmark_id)` holds, in the reading statement's snapshot, only
  when the answer is covered and has its dependencies, the benchmark owes no debt, no waiting ask
  names it, one of its groups or families, a digest its totals hold (the benchmarks a digest ask
  is routed to) or everything, and no score queue row names one of its families. It checks
  `replaced_keys`/`replaced_rows` via one grouped `FULL OUTER JOIN` against one `unnest` (with
  `fresh_actual` correlated to `fresh_manifest`) and checks `writer_version < WRITER_VERSION`
  index-only through `ix_leaderboard_task_totals_writer_version`.
- **Deletion.** Deleting a benchmark deletes its debt with its audience rows, at both points.

### The readers' Model groups page (STA-879, Model)

After the reader step, `rebuild_benchmark` calls `store_reader_model_pages` and then
`store_reader_group_pages` in the `reader_pages` phase. Each commits separately, even on a
pass with no owner board marked. The first stores the benchmark's model setup as ordinary
readers see it. `GET /custom-benchmarks/{id}/leaderboard/model-groups` serves that Model page
to a covered reader (STA-880, below). The Standard endpoint serves the second page under
the checks in the next section.

- **Evidence.** `reader_folded_evidence` (`leaderboard_totals.py:285`) reads the manifest's
  `replaced_keys` in the statement that checks `reader_fresh`. With a fresh answer it folds the
  owner's `creator = ''` rows outside those keys with the `audience:ordinary` rows; with none it
  returns None and nothing is built.
- **Access.** `build_reader_model_page` scores the setup with no principal. Its tasks are
  `task_visible_to(None, benchmark_id=B)` and its runs `shared_group(None, RunGroup,
  benchmark_id=B)` (`leaderboard_groups.py:163`), the terms `reader_group_scope` counts with.
  On a live published benchmark both equal the shared-reader terms the owner's build takes
  (ADR-0056 decision 1): each benchmark-context branch requires `~public_benchmark()`
  (`task_access.py:286`, `benchmark_access.py:207`).
- **Row.** `analyze_reader_model_stats` holds one row per setup. `_keep_page` derives its page
  id with audience `audience:ordinary`, so it differs from the owner's page id for the same
  coverage. The row keeps a private copy of its evidence parts for REST.
- **Stamp.** The row keeps the manifest generation, base generation and the owner page's
  `computed_at` it was built on (`reader_page_stamp`, no row unless `reader_fresh` holds). A pass
  whose stamp matches skips. The write transaction takes `_share_benchmark`, `lock_owners`, then
  `lock_setup` (exiting with `RebuildPass()` if `_share_benchmark` returns false), matching the
  benchmark-then-owner lock order of `store_reader_group_pages` while keeping `lock_setup` against
  concurrent setup stores. Under those locks the stamp is read again: if `reader_page_stamp`
  returns no row (benchmark gone or `reader_fresh` false) the build is dropped with
  `RebuildPass()`, and if a newer fresh stamp committed the build is dropped with
  `RebuildPass(again=True)` so the workflow retries even when that writer asked no pass. Live
  writes that move a fresh stamp outside `rebuild_benchmark` also ask a benchmark rebuild under
  their existing locks: `store_readers` on uncovered-or-unread-to-covered whole writes
  (`first_coverage_writes`) or benchmarks with a stored `analyze_reader_model_stats` /
  `analyze_reader_group_stats` row (one savepoint-isolated batched `UNION` lookup under
  `lock_owners`, falling back to asking remaining live writes if the lookup fails so the drain's
  owner writes still commit), `_store_reader_gap` on live `backfill_reader_totals`
  writes (skipping orphan cleanups), and `store_model_group_settings` (`ask_reader_rebuild=True` in
  `build_model_setup` under `lock_setup`: on a benchmark page write when there was no prior stored
  page (`not had_page`, even without a `computed_at` change) or `AnalyzeModelStats.computed_at`
  moved and either `AnalyzeReaderModelStats` holds `settings_id` or `LeaderboardTotalsAudience`
  holds `(benchmark_id, 'audience:ordinary')`, and on deleting an existing `AnalyzeModelStats` row
  only when `AnalyzeReaderModelStats` holds `settings_id`); `rebuild_model_group_settings` and
  `store_reader_debt` emit no self-ask. When the
  readers get no page (no saved group, or a setup their live read refuses with
  `BenchmarkRevisionNotFound`), the row keeps its stamp with no page, empty coverage and both score
  flags false: readers are then scored live, never shown an empty board.
- **Served (STA-880, Model).** `_stored_model_page` (`leaderboard_model_groups.py`) asks
  `reader_stored_page` (`ordinary_reader.py`) first, for a signed-in reader who is not the
  benchmark's owner. It serves the page cut by the read's sort, offset and limit, with the
  read's own score flags, only while all hold, each miss logging
  `leaderboard_reader_miss reason=<reason>` through `info_line` (production's root is WARNING),
  with no account or benchmark id, and leaving the owner store, live read or Building as before:
  `operator`, the reader is not an admin; `no_grant`, the benchmark is published and
  live or shared with the reader (`audience_statement`); `organization`, the reader is not in the
  benchmark's organization, whatever its state; `extra`, on a benchmark that is not
  published and live, the reader holds no private or unapproved run group, owner-only trial,
  private-configuration job or task version of a page family the audience cannot see, each an
  `EXISTS` from their own rows (`extra_terms`); `stored`, the row has a page built on the current
  stamp (`reader_page_stamp` returns no row unless `reader_fresh`), and its evidence
  parts restore and its page validates (`_answer_reader_page`). An absent or stale page
  leaves the read to its existing path, with Building supplied by the owner path (the table
  wakes no reader). A definition save makes `reader_fresh` false in its
  own commit, so the old page is not served between the save and its rebuild; until the owner's
  page is rebuilt, the older read answers Building, as it did. On a published and live benchmark
  (`public_benchmark`, `task_access.py:60-67`) the older read counts the shared scope for every
  account (`leaderboard_groups.py:143-144`, `:233-245`, `:322-331`, `:367-381` for lineage,
  `:471-475`), the same rows the readers' answer reads there, so no reader's own rows reach the
  page and `extra` is not run. The admission read selects `public_benchmark()` as `live`
  and the check runs only when it is false. A covered read pays
  `reader_fresh` once, in the page read.
- **Failure and recovery.** A failure logs `reader model page failed benchmark=<id>
  setup=<id> type=<exception> error=<message>` and fails the pass. `ask_owed_rebuilds` also starts
  each benchmark that has a readers' manifest (`audience:ordinary`) and a stored owner setup page
  (`AnalyzeModelStats.page IS NOT NULL`) with no `AnalyzeReaderModelStats` row matching
  `(settings_id, manifest.generation, manifest.base_generation, AnalyzeModelStats.computed_at)`
  (`unbuilt_reader_pages`). For both kinds of reader page, startup and the writer's
  freshness check also require `workflow_enriched: true` on a stored page. A blank partition
  without a page can keep its stamp.

### The readers' Standard group pages (STA-879a)

`reader_group_pages.py` stores each group's current revision in `analyze_reader_group_stats`.
`_group_pages` asks the same scorer as the owner build for the default page first, then each
other partition it lists. The scorer uses the readers' fold above. With no fresh fold the
step leaves the stored rows alone.

- **Inputs.** Runs, slots and legacy task sources use `shared_group` with the benchmark and no
  account. This excludes owner-only runs, draft overrides and runs with an unapproved generated
  task. Saved aliases use the same task access as the readers' family choices. Snapshot metadata
  uses the same `shared_group` scope (2026-12-17): on a private benchmark a revision that a
  run group references or that names comparison sources is listed only through a committed
  group launched on it or a committed comparison source, so another account's draft or
  unapproved run lists none, as on a grant reader's live page. A save from current
  membership and a launch snapshot whose run groups were all deleted stay listed. On live
  published benchmarks a snapshot needs a shared run or an unpinned snapshot with a nonempty
  list of public members. A hidden selected source leaves the legacy page's
  `source_unavailable` flag set.
- **Storage.** The key is `(benchmark_id, group_id, partition_id)`, with an empty string for
  no partition. Each surviving key keeps its board id. The row holds the saved position, default
  flag, task keys, score flags, sort orders and coverage of complete and incomplete rows.
  Legacy coverage also includes the benchmark's listed tasks under the same publication
  rule as the owner build, and the selected source run if the ordinary audience can see
  it. These inputs count toward the page id even when they contribute no samples.
  `_keep_page` uses the ordinary audience for the page id and keeps evidence parts in the
  same private column as for Model. A `BenchmarkRevisionNotFound` replaces the group's partitions
  with one stamped row without a page or evidence. A scored page with no rows keeps its page
  and empty parts. The writer deletes obsolete keys. Deleting the benchmark cascades to its rows.
- **Freshness.** The step skips a complete set of saved groups when each group's row count
  matches its stored partition count and each stamp matches. The stamp includes both generations
  and a digest of the ordered definitions, selected legacy tasks, source run and version setting.
  The writer checks the stamp again under lock ([ADR-0056](../adrs/adr-0056-benchmark-reader-totals.md)).
- **Served (STA-881 R6).** `read_leaderboard` asks for the reader page before the owner
  store for a non-owner who names a saved group without naming a revision. The reader
  selects the named partition or its own default. Operators, members of the benchmark's
  organization and accounts without a share or live publication miss the reader page.
  On a benchmark outside live publication, the private or unapproved groups, owner-only
  trials, private-configuration jobs and extra task versions in the Model rules above
  also cause a miss. The version check includes all stored partitions of the group.
  The page must match both audience generations at a fresh manifest. Read-time score
  flags cover its task ids. The response uses the reader row's build time, the matching
  owner partition's build time when present, and the requested facets, sort, offset and limit.
  A missing, stale or invalid page uses the existing owner-store then live path. A hit logs
  `answer=readers`.
- **Recovery.** A failed write rolls back the benchmark's Standard changes and fails the pass.
  At startup, `unbuilt_reader_groups` counts groups with their expected number of partitions
  at the manifest's generations. `ask_owed_rebuilds` asks for a pass if that count differs
  from the saved group count, using one for a benchmark with no saved definitions.

Both reader tables now follow the owner tables in the queue and mark flag
functions. Their writers mirror the inline evidence into named board parts
and publish the fresh page's direct-share grant under the pass-five lock.
Deleting a reader row calls `analyze_board_parts_drop`. Replacing a page on
the same board removes evidence parts for the old version and keeps the board
mark. Debt routing marks the grant as updating until a fresh writer replaces
it. See [ADR-0129](../adrs/adr-0129-reader-page-grants.md) for when either
reader page gets a grant and what withdraws it.

On custom benchmarks, Leaderboard and Analyze prefer a granted reader page
to the owner's page for a non-owner. Owners, operators and members of the
benchmark's shared organization cannot receive that reader page through Zero.
For `board_computed_at`, Model uses `owner_computed_at`. Standard takes
`max(computed_at)` over the matching owner partition with a page ID,
or null when absent. The aggregate returns the time without the owner's
page. Either the grant's `updating` bit or the page's `scores_updating`
sets the reader's updating flag.

## Tool names, judges and sectors (2026-11-04)

The board build adds three sections to the document, and the status read adds one.

- **`tool_names`**, split by configuration. `analyze_queries.TOOL_NAMES` reads each scored
  trial's stored trace projection whose `trace_status` is `available`. It sums the per-name
  counts of `inner_tools` (a code-mode script's calls unpacked), else `tools`, and the
  `mcp_servers` map, per configuration. Each row gives calls, trials that made one, `traced`
  (the configuration's read traces), `per_trial` and, for a tool, its class from
  `trace_tool_metrics.tool_class` under the harness that called it most. Since 2026-12-22
  (STA-1307) `per_trial` averages by task, as Tool calls does: `tool_names` divides a task's
  calls by its read traces, then averages over the tasks that have one, a task without the
  call counting as 0. Until then it was calls over `traced`. Antigravity calls
  MCP tools through `call_mcp_tool`, so its servers come only from `mcp_servers`; Codex names
  `mcp__<server>__<tool>` in `inner_tools`. A call written in a script counts once, however
  often a loop runs it. The web's "Tools called" card shows the table. Since 2026-12-23 (STA-1514)
  it opens on MCP servers when a run group it draws has a server row, else on Tools, until the
  viewer presses one (`ToolTable`); a run group left without a column does not count. Since 2026-12-22
  (STA-1232) the trial measures `tool_calls` and `mcp_calls` sum these same maps for every
  harness, so Tool calls and MCP calls count what Tool mix splits and this table lists.
  One MCP server is one name (`_server_spellings`): a name that equals exactly one other on
  the board once that one's punctuation is `_` takes its spelling, as Codex writes
  `vita-runtime` as `vita_runtime`. On production (read-only, 2026-12-22) 11 servers had two
  names this way, each called under both on at least one task, and none of the 4,551 server
  names tasks declare equals another. Names differing in a letter or in case stay apart, as
  does a `_` name that two others match; tools' own names are never joined.
- **`sectors`**, built by `analyze_sectors.board_sectors` from the board's cells and
  `analyze_sectors.labels_query` (STA-1409, 2026-12-22) on the registry's current version.
  For each counted task family (`trial_outcomes.task_org`, `task_name`), `labels_query` takes
  the taxonomy labels of the newest visible version listed by the benchmark
  (`_benchmark_listed_tasks`: `custom_benchmark_tasks` joined on `(task_id, digest)` under
  `public_task()` for live public benchmarks or `visible_to(viewer)` for private ones) or by
  the canonical dataset (`_dataset_listed_tasks`: `canonical_dataset_tasks` under
  `public_task_clause()` for public boards or `visible_to(viewer)` for custom boards), falling
  back to the newest version among the board's counted trials (`COALESCE(listed.task_id,
  ran.task_id)`) when the family is absent from the visible listed set. Scores remain on the
  versions that ran, while counting under the listed version's sector; if the newest listed
  version is unlabelled, the task counts as unlabelled. Editing a task's controlled taxonomy
  (`controlled_taxonomy.persist_controlled_taxonomy` when scalars or `(axis, term_key,
  is_primary)` assignments change, batched once after the multi-group loop in
  `controlled_taxonomy_backfill.backfill_controlled_taxonomy` and after the loop in
  `fork_taxonomy_backfill.backfill_fork_taxonomy`, and merged into `project_then_mark` with
  `dataset.dataset_id` in `harbor_dataset_publish._publish_locked`) marks every affected app
  Analyze board and model setup via `mark_taxonomy_boards` -> `mark_family_boards` (`DATA`,
  cause `taxonomy`) under `lock_order.STAGES` (`tasks..members` before sorted `owners` before
  `marks`). A task counts once per axis, in its primary term, or in
  every term it carries when it has none (no environment label has one); a task with no
  label is "unlabelled". Per axis (domain, capability, and environment only when half the
  tasks carry one), it stores:
  - terms with task counts, thin flags, low-confidence counts, and secondary counts (tasks
    that carry the term but are not counted in it); the web reads neither count since
    2026-11-13 (see "The composition card has no label columns" below);
  - per configuration and term, for `KEYS`, `value`, the registry's aggregate of the task means
    (a median for output tokens, wall time and agent time since 2026-12-22, STA-1224), and their
    `mean`, with `mean_interval`'s 95% t interval for reward from five tasks up, which the web
    holds to 0 to 1 (STA-1281). On sectors drawn at random from RandomBench it held the true mean
    89% of the time at 5 tasks, 92% at 7 and 94% at 10; the bootstrap before it, 84%, 88% and 91%;
  - strong or weak marks against the configuration's own other tasks, on terms with five or more
    of its scored tasks inside and outside (STA-1281, 2026-12-22): `_shuffled` shuffles its
    rewards between its tasks 20,000 times, and p is twice the smaller share of shuffled gaps
    at or past the real one (at most 1), the real order counted as one. One Benjamini-Hochberg runs
    over every configuration and term of the axis, q below 0.10. The seed is the configuration
    and axis, so two builds of one board agree. With RandomBench's tasks shuffled between
    sectors, so no mark was real, 13% of 300 boards had one; the bootstrap before it marked all
    60 tried. The real board went from 17 marks to 0. The smallest p is 1 in 10,000, so on an
    axis of more than about 1,000 tests one real mark alone cannot show (RandomBench has 224 on
    its larger axis). The web offers no marks card on a board without `shuffled_marks` (the Strong
    and weak sectors rule under "Rules that hide");
  - the compared configurations' order per term on the tasks they all ran, with Kendall tau-b
    over their reward values against their overall ones (a tie counts as a tie). `leaders`
    names the ones sharing the term's top value. `reversal` (the web's "Place changes") is
    true only when none of them leads overall and each is really ahead of every overall leader
    on those tasks (STA-1225, 2026-12-22): `analyze_statistics.pair`'s paired t p, or its sign
    test p when every difference is equal and not zero, the largest of the pairs on a tie, then
    Benjamini-Hochberg over the axis's terms with another leader, q below 0.10. The web
    names no other move ("Where the order changes" under "Rules that hide"). With RandomBench's rewards shuffled between groups 400 times, so no
    lead was real, this said yes on 9% of the boards and a paired bootstrap on 83%. On the real
    board it says yes in 0 of 26 terms, where the untested rule said 21. A row without `leaders`
    was stored before the test, so the web reads no change from it;
  - the sector-balanced score beside the task-weighted one.

  The overall order and the task-weighted score are taken over the board's shared tasks
  (`params["shared"]`, every compared configuration's reward), so a task only some
  compared configurations ran, which `compared_set` admits, moves neither.

  `cross` holds each
  domain-by-capability pair of five or more tasks, largest first and ties by domain then
  capability key (so equal pairs keep one order across builds, 2026-11-13), with each run
  group's mean reward over the pair's tasks it has a reward for and their count (`n_tasks`,
  added 2026-11-13); the bars of the web's "What the benchmark is made of" card draw it.
  Term names come from `TAXONOMY_REGISTRY`.
  The approved plan (`.notes/plans/2026-11-03-sector-analytics-plan.md`) stored per-cell
  sector tables written as each trial scores; the board build computes the section instead, as
  it computes every other section, and those tables wait for the incremental board pass.

  The public site's `analysis` part (2026-11-13) shows this section's domain counts and `cross`
  pairs, but not from the stored board, which is the owner's and counts owner-only and
  draft-revision runs a stranger cannot see. `analyze_stats.public_sectors` takes the rows of
  the stranger's own model-group page and selects their trials as `_document` does
  (`_selection`, then `_failed_attempts`). It reads the reward cells alone (`REWARD_CELLS`, the
  `CELLS` reward rows without the other measures' joins) and the task list, and runs
  `board_sectors` unchanged over label rows the listing takes from its member versions, in
  place of `labels_query`. Over the same stranger pool and visible listed versions, its
  section equals `_document`'s, less the cells of the measures it did not read
  (`test_the_part_is_the_apps_sector_section_over_the_strangers_pool`). `_group_windows` gives
  both builds the task versions each saved group admits. The refresh holds the part by the
  same `run_going_on` rule that holds this board, so a run does no public sector work until
  it ends, or is paused with nothing it launched still going ("The public site's
  listing" in `okf/datasets/custom-benchmarks.md`).

  The public `measures` part (2026-11-15) carries the `configs` rows and usage `rounds` of the
  measures in `public_benchmarks.MEASURED`, over the same stranger pool: the listing pass takes
  `page_selection` once and hands it to both `public_sectors` and
  `analyze_stats.public_measures`, and `_document` and `public_measures` share `_binds`. It
  copies those rows from the setup's stored board (`_stored_measures`) when the board has no mark
  and each stranger row's configuration counts the same trials there, and otherwise reads
  `KEYED_MEASURES`: one statement over `KEYED_BASE` returning the cells and the `CONFIGS`
  aggregate (`_AGG`) as two JSON arrays, so the trials are read once. `KEYED_BASE` binds `:keys`
  and limits each `RAW` branch to them. The board's own reads fill those slots
  with nothing, so `BASE`, `CELLS`, `CONFIGS` and every other filled query read byte for byte as
  before (`test_the_boards_own_queries_read_byte_for_byte_as_before` pins their digests).
  `analyze_cells.STORED` is the exception since 2026-11-23: it reads the counted trials from bound
  arrays, not the stored table, and the same test pins its own digest. On RandomBench (production,
  read-only, 2026-11-15) the keyed read returned
  35,018 cells against 118,043 unkeyed, in 4.5 to 6.4 s against 10.9 to 16.7 s, with the part
  equal both ways on three passes. A row is shown under `analyze_cells.public_keys`, the
  `config_keys` prefix rule over a sha256 of the same input, never under its config key.
- **`stats.judging`**, added per viewer by the status read (`analyze_judging.board_judging`),
  as `regrades` is. Since STA-894 both come from one statement, `analyze_judging.visible_grades`:
  every `trial_grades` row of the board's runs the viewer may read (`job_visible_to`,
  `trial_visible_to`), counted and additional, null rewards included, in `submitted_at` order.
  The runs are the roots of the board's trial ids, less the attempts a retry replaced
  (`held_by_a_round`, STA-1226): `visible_grades` returns `[]` without
  querying when `trial_ids` is empty, and otherwise joins a `DISTINCT`
  `trial_outcomes.root_trial_id` subquery (`grade_roots`) on `trial_grades.run_trial_id`
  with correlated `OFFSET 0` `LATERAL` lookups for `Trial` (`visible_trial`, applying
  `trial_visible_to`) and `JobSubmission` (`visible_job`, applying `job_visible_to`), so
  the roots, the grades and the viewer's access come from one snapshot; the trial ids
  themselves come from the board's own earlier read. Since STA-895, non-admin calls share
  one `grade_roots` CTE between `trial_grades` and a same-statement `UNION` of candidate
  `grading_job_id` and non-null `Trial.job_id` values passed to `trial_visible_to` and
  `job_visible_to` via `candidate_job_ids` (keeping `IN` and both STA-949 laterals); the
  union is itself one CTE (`grade_candidates`), because each access rule limits its jobs
  to it and would otherwise rebuild it (STA-1351), while
  admin calls keep the `grade_roots` subquery without building unused candidates. `regrades` and
  `board_judging` both use only the rows with status `scored` and a reward (`scored_grades`,
  STA-1230; comparable grades pass the same test), so on every lane an `errored` or `missing`
  grade, even one with a reward, counts in neither grader card, names no judge and adds no lookup,
  source, contract or count. It reads each grade's judge from its grading job's `REWARDKIT_JUDGE`,
  `REWARDKIT_MODEL` and effort selector (`jobs.judge_selectors_for_jobs`) and names it by model
  and recorded effort (`counted_judge_label` over `evaluation_config.judge_model_identity`), so
  a CLI and an API-key route of one model at one level are one judge (principal, 2026-11-28).
  A grade with no recorded effort stays apart from one that has it, an Antigravity,
  OpenRouter, CheaperInference or Gradiated judge keeps its own prefix, a judge the registry
  cannot resolve keeps its selectors as its name, and a job that names no judge is labelled
  "no judge". It reports:
  - each judge's grades and runs;
  - for each judge pair, the runs both graded (a run's grades by one judge averaged), mean
    difference, mean absolute difference, Pearson r and Spearman rho (neither when one side's grades are
    all within 1e-9);
  - for each judge that graded a run more than once, the pooled within-run SD (every run's
    squared deviations over their total degrees of freedom), the share of repeats within 1e-9 and
    first-against-second r, grades read in `submitted_at` order;
  - Fleiss' kappa over runs three or more judges graded, a grade of 0.5 or more (within 1e-9, `reaches`) read as a pass;
  - the run groups holding runs graded more than once (from `analyze_board_trials`; a run
    two model groups hold counts in each), each named by the board's own key (`analyze_cells.config_keys` over the board's stored
    configurations), which the page labels;
  - `reference_agreement` (ADR-0034 option B, STA-111): per-viewer ROC-AUC (unthresholded
    SciPy Mann-Whitney U divided by `n_pos * n_neg`, half credit for ties, within 1e-9), precision and
    recall at `PASS_LINE` (0.5 inclusive, within 1e-9) for each named candidate judge against each named
    reference judge on comparable scored runs. `visible_grades` joins an aliased `Task`
    (`grade_task = aliased(Task)` so `trial_visible_to` subqueries never auto-correlate) and
    matches non-nullable `(run_trial_id, source_agent_job_id, task_id, task_digest,
    task_version, scoring_contract)` where `scoring_contract` is the task's resolved
    `RewardMapRow` from `reward_rows` (excluding digest-only `task_id=None` or unresolved
    rows, and calling `reward_rows` only on multi-judge runs). Retained-evidence consistency
    is checked in two lane-normalized namespaces (`_evidence_parts`): tree-level CAS/retained
    references (`retained_output_ref` and `cas:` `source_evidence_digest`) must agree, and
    local trial-subtree digests (non-`cas:` `source_evidence_digest`) must agree, so
    cross-lane local/remote regrades of the same retained output pair cleanly while
    same-namespace conflicts are rejected. Legacy NULL `source_agent_job_id` rows resolve via
    a conditional PK lookup when needed. Repeated usable grades of one judge on
    one run average into one observation. `no judge`, unnamed CLI judges (`judge_model_unnamed`),
    self-pairs, missing/errored/non-finite rewards and mismatched revisions or contracts are
    excluded; zero denominators and single-class references yield `None`. The Grader agreement
    section renders these in the **Agreement with a reference judge** card (`j-reference-agreement`)
    with a reference selector, upright bars for ROC-AUC/Precision/Recall and a counts table.

  On production (read-only, 2026-11-04) it read in 70 to 140 ms. On 2026-12-12 a
  contributor's two grade reads (`_regrades`, then `board_judging`'s) took about 28 and 30 s
  each per status (STA-863 ledgers; which is which is inferred from statement order). On a
  scratch database shaped like production (14,342 jobs; a board of 1,386 runs, 360 tasks and
  21 groups), the one statement took 0.01 to 0.70 of the two reads' time for an admin, the
  owner, a shared reader and a stranger, under forced generic and custom plans, with the
  same rows (STA-894). The literal single read with `IN (subquery)` took up to 1.66 of their
  time under a generic plan, which looped every grade in the table against the roots.
  In STA-949 (2026-12-13, dev Cloud SQL PG 18.7), `ANY(ARRAY(...))` was estimated at 10
  rows for RandomBench's 5,666 contributor-visible grades (5,761 board trials, 5,712 roots),
  causing a nested loop against visible trials (7.8–8.0 s warm with STA-946's hashed
  `_shared_job_ids`; 6.1–9.1 s on pre-STA-946 main), while plain `JOIN`/`IN` regressed to
  5.3–13.2 s under `force_generic_plan` and 33.5–45.1 s before STA-946. Joining `grade_roots`
  with correlated `OFFSET 0` `LATERAL` visibility fences drives from candidate grades by PK
  under both custom and generic plans, dropping RandomBench contributor reads to ~0.5–0.9 s
  with STA-946 (and Writing Output Bench to ~0.4–0.6 s) with no regression before STA-946
  and exact row parity across `contributor`, `dev` and `admin`.
- **`stats.invented_claims`**, added per viewer by the status read
  (`analyze_invented_claims.board_invented_claims`), as `regrades` and `judging` are (STA-111,
  ADR-0034 H1). Its runs are the board's scored ones (`analyze_judging.run_configs` with
  `outcome_class = 'scored'`; a run two model groups hold counts in each and once in the total).
  It reads the `analysis_attempts` rows `analysis_findings.project_findings` wrote for those runs
  (a regrade's attempt by its `root_trial_id`) with an `invented_claim_schema` in `SCHEMAS` ({1}),
  from READY reports on trials the viewer may see (`trial_visible_to`). A report counts only when
  `analysis_facts(...).readable` admits it and `may_read_analysis_metrics` does, so a round report
  counts only for its launcher and admins, on custom benchmark, public dataset and model-setup
  boards alike. It finds those reports first, one row each, and drops any whose metrics the viewer
  may not read before `analysis_facts` runs; then one `DISTINCT ON (root_trial_id)` statement gives
  each run its newest assessment from the eligible reports (`coalesce(ended_at, created_at)`, then
  the higher report id, then the report's earlier results line), so one row per run reaches Python
  however many reports assessed it (STA-111 review); a newest null gives no label and no older report
  is read instead. Per run group and for the board it returns `invented`, `assessed`
  (invented plus not), `unknown` (scored runs with no usable assessment) and `rate`
  (`invented / assessed`, null at none assessed). Uploaded reports are never projected, so they
  never count. The Model-judged hallucination (invented-claim) rate card in Outcome and quality
  follows the half rule ("Rules that hide", STA-1218) over each run group's scored runs (`assessed` plus
  `unknown`). It is hidden while no run group passes, and its totals are under (i).

  On a scratch database (2026-12-12: 1,400 runs, 21,406 trials, 26,009 attempts in 204 reports)
  the first form read in 43 to 47 ms for an admin and 168 to 181 ms for a contributor, most of the
  contributor's in `analysis_facts`; its attempts statement drives from `ix_trial_outcomes_root_trial_id` (12 ms).
  With 200 more reports by another user's round, each assessing every run (306,009 attempts), that
  form took 2.3 to 5.4 s for either viewer and the current one 0.71 to 0.79 s for an admin and 0.40 to
  1.42 s for a contributor (medians 0.58 and 0.71 s over two runs), with identical results; what is
  left grows with the attempts on the board's runs inside Postgres's index scans.
  Production counts are unmeasured, since no report yet records the assessment.

Two extractors change with it. `setup_seconds` reads Harbor's `environment_setup` phase,
else the trial's `started_at` to `agent_setup.started_at`: 2,604 recent trials carry no phase,
and on 1,837 that carry both the gap matched the phase within 2 s at p95 (2026-11-04).
`TOOL_CLASSES` gains the 2026 antigravity-cli file tools (`read_file`, `write_file`,
`edit_file`) and grok-build's command-output tools, which `unknown_tool_names` listed.

A board built before these sections lacks `tool_names`, one of `BOARD_SECTIONS`, so the
start-up pass rebuilds each once. After merge, `ge-ingest score-projection-check --requeue` re-projects
stored values for the `TOOL_CLASSES` rows and the environment-setup derivation this PR adds.

The web board opens each per-task card (`t-task`, `b-task`) and the Tasks section's discrimination
card (`k-disc`) on the chart view (`useState<"chart" | "table">("chart")`, STA-795, 2026-12-11),
with the searchable table behind the Table switch; before STA-795 those three cards opened on the
table.
Since 2026-12-23 (STA-1514) `k-disc`'s chart and table open on the clearest separating tasks
(`clarity` in `board-charts.ts`): those with a significant positive discrimination first, then the
rest from the highest value down. Before, they opened on the lowest values; the table still offers
Weakest first. Difficulty against discrimination's (i) says how many tasks it draws no dot for and
why (`undrawnTasks`), and both cards give one reason when they have no task to draw (`noTask`).

## Stored as parts

Since 2026-10-28 (`20261028_analyze_board_parts`), every board and judge row has a
`board_id` that refreshes keep. Its document lives only in `analyze_board_parts`
(`services/analyze_parts.py`), one row per part, each named by a JSON array and carrying
a sha256 `digest` of its content. A refresh writes a part only when its digest changed,
and deletes the parts the new document no longer has. A statement-level delete trigger on
each board table removes a deleted row's parts, including rows that a benchmark or
publication delete cascades to. The parts are:

- `["cells", <config>, <task>]`, `["task_field", <task>]` and `["tool_names", <config>]`
  hold the rows one scored trial can change (`SPLIT` in `analyze_parts.py`). When one of
  those sections is absent from the input document, `split` writes no keyed parts and omits
  the key from `["board"]`, so assembly leaves it absent. When the section is present with
  no rows, `split` writes no keyed parts and stores `[]` in `["board"]`, so assembly keeps
  `[]`. When it is present with rows, `split` writes keyed parts and stores `[]` in
  `["board"]`, and assembly replaces `[]` with the flattened rows from those parts (in
  `assemble_text`, by dropping that key from `["board"]` before splicing).
- `["tasks"]`, the task list when `"tasks"` is present in the document. Until 2026-11-30 (STA-110) a `["stats", "task_corr"]` part held
  the task correlation matrix. The STA-110 migration deleted every such part, so
  `assemble` (`analyze_parts.py`) and the web's `assembleBoard` read no `["stats", …]` part.
- `["board"]`: everything else, configurations, statistics and pairs included.

Since 2026-12-22 (STA-1392, [ADR-0089](../adrs/adr-0089-analyze-first-view-parts.md)) `split`
also stores, for a document that has `cells`, what a page needs to open without them. No page
reads it yet.

- `["task_values", <config>]` holds `{tasks, mean, n}`: the run group's tasks sorted by key,
  then per measure one mean and one count for each of those tasks, null where it has no cell.
- `first_view`, a key of `["board"]`, holds `cell_range` (per measure the number of cells, `n`,
  and the `low` and `high` over their `lo` and `hi`, a missing bound read as the cell's mean),
  `frontier_tasks` (per run group its tasks with a reward, `reward`, and how many of those have
  a cost and a wall time, `cost` and `wall`, from `FRONTIER_MEASURES`), `task_values` (each
  values part's digest by run group) and `later` (one digest over the names and digests of the
  values, `task_field` and `tool_names` parts, so `["board"]` changes when one of them does).
- Since 2026-12-29 (STA-1840, [ADR-0111](../adrs/adr-0111-team-agent-analytics.md)), team and
  multi-step boards also store sanitized `configurations[*].team` roster metadata and optional
  `workflow_modes` (derived from team detection and declared task steps `has_steps`, with no
  `trial_rewards` slash scan) in `["board"]`, plus unkeyed lazy document parts popped by
  `TEAM_APART` (`["team_seats"]`, `["team_seat_tasks"]`, `["team_roles"]` and `["workflow_steps"]`). No empty
  placeholders remain in `["board"]` to overwrite these parts when earlier readers
  assemble them during a rolling deploy. Each seat inside
  `["team_seat_tasks"]` stores sparse `task_indices` with aligned `n` and `mean` arrays
  unpacked from SQL-collapsed `array_agg` rows; `TEAM_SEATS` caps scanned `trial_team_members`
  rows per config before `GROUP BY` (`CROSS JOIN LATERAL` over `tm.trial_id = ANY(ct.trial_ids)`
  with deterministic `ORDER BY tm.trial_id, tm.seat_name` and unconditional
  `LEAST(4_000, 64_000 / config_count)` scan budget), keeps up to
  `MAX_CONFIG_SEATS` (100) seats per config within a board-wide `MAX_BOARD_SEAT_ROWS` (160,000)
  cumulative `cfg_trials` final-join budget (`ORDER BY rn, config COLLATE "C", seat_name COLLATE "C"`,
  rejecting TOAST-compressed or `> 256`-byte `seat_name` in O(1)), bounds `configurations[*].team`
  metadata to `MAX_BOARD_META_SEATS` (1,000) seats board-wide and `MAX_LINEUP_LABEL_CHARS` (256),
  and `TEAM_SEAT_TASKS` enforces an
  unconditional board-wide round-robin budget (`MAX_BOARD_SEAT_TASK_SEATS = 256`,
  `MAX_BOARD_SEAT_TASK_CELLS = 32,000`, 0 seats if tasks exceed 32,000) before joining
  `trial_team_members` / `trial_actor_metric_projections` on PK. `TEAM_SEATS` bounds all 8
  singular text identity columns (`role`, `planned_*`, `observed_*`) to uncompressed `<= 256` B
  in O(1) via strictly-ordered `CASE` checks, preserves canonical `seat_drifted` equivalence
  (preserving `drifted = null` when both non-empty sides include an oversized/compressed value
  without proven bounded drift), computes
  singular identity and bounded `labels` (`<= 1,024` B uncompressed) with O(1) streaming
  `min = max` consensus (zero `count(DISTINCT ...)` state), tracks `has_planned_*`, reads strict
  `trial_actor_metric_projections.cost_usd` only, computes unclamped `cost_coverage` using
  `known_cost_trials` and all-scored `unmeasured_call_trials` (`am.total_calls IS NULL`), and
  reads `am.document` scalars/tool classes only when inline uncompressed `<= 2,048` B
  (`MAX_ACTOR_DOCUMENT_BYTES`, zero TOAST detoast). Their names and digests are hashed into
  `first_view.team_later` (omitted when none exist), leaving `first_view.later` and
  `VIEW_PARTS` unchanged. Single-agent, single-step boards run zero team SQL queries and emit
  none of these parts (`team_analytics` in `BOARD_SECTIONS` rebuilds existing built boards
  once). REST `_alias_edits` aliases hidden task keys inside `["team_seat_tasks"]`, strips
  hidden tasks' `has_steps` flags in `["tasks"]`, and redacts `"multi_step"` from
  `workflow_modes` unless a visible task carries `has_steps`; `analyze_team` sanitizes seat
  names, identity fields, and labels via shared `leaderboard_workflows.safe_team_text` /
  `safe_team_labels` (dropping unsafe seat names, private paths, and secret markers), and no
  part holds `startup_error`, `trajectory_path`, or `trace_digest`.
- A board reads steps when any selected task has `runtime_has_explicit_steps` or the
  `multi-step` tag (STA-1840-C). Undeclared phase rows alone cannot trigger the read.
  A plain single-agent board with a `judge/quality` reward runs zero actor queries.
  The board combines phase names from scored runs with names from verified grade
  dimensions. Each counted trial contributes once per name. The 50 most frequent names
  per configuration stay separate, with ties broken in C order. Compressed run names
  and those over 256 stored bytes go straight to overflow.
- Usage, rewards and `team_seats[*].steps` share that ranking. The query groups excluded
  records under an empty key. The board marks this group with `is_other: true` and calls
  it `__other__`, or `Other / overflow` if a retained name trims to `__other__`.
  Totals and means use the contributing records. Trial counts use distinct counted grades.
  Step seats use the seat scan and join budgets above and must belong to the run's roster.
  The same 2,048-byte actor document check applies to both step queries. Both lists trim
  step and seat names and omit rows that fail the public text or 256-byte check.
- Step dimensions come from scored `trial_rewards` on the counted grade, including a
  Replace regrade. The nonempty prefix before the first slash must occur once as a
  step name in that grade's `step_results`. Its verifier reward map must contain the
  full suffix. A renamed step keeps its grade even without a matching run projection.
  Only projections contribute usage and cost coverage. There is no dimension count limit.
  The configuration's `oversized_reward_records` counts scored records whose flattened
  names are compressed or exceed 256 stored bytes, including root keys that cannot
  safely be classified. The field is absent at zero.
- On benchmark and dataset REST reads, any hidden task removes
  `workflow_steps`, each seat's `steps`, `step_rollups` and configuration
  `oversized_reward_records` from the response. These figures pool trials across
  tasks, including tasks that did not declare steps. A visible task with steps keeps the
  `multi_step` mode, and ordinary seat metrics remain available.
- When the seat query returns rows, `TEAM_ROLES` applies the same sample and cumulative
  join budgets as `TEAM_SEATS`. The role query omits the 100-seat display limit.
  It groups retained seats across configurations by role, labels, CLI, model and reasoning.
  Before grouping, it skips compressed seat names and those over 256 stored bytes. It treats role
  and planned or observed runtime fields outside the same bounds as missing. Each runtime
  field uses the plan first, then the observation. Missing fields group with empty strings.
  Compressed label maps and maps over 1,024 stored bytes group with the empty map.
  The query keeps up to 200 groups by descending seat count across configurations.
  Ties use role, CLI, model, reasoning and label text in C collation order.
  `lineups` counts distinct configurations and `seat_instances` counts distinct
  configuration and seat-name pairs within each group. Each retained seat contributes
  metrics once per root trial, even when overlapping configurations retain different
  seats. Role and seat rollups use the same rules for `drifted`, cost coverage and TTFT.
  The `["team_roles"]` part holds these appearances and contributes to `first_view.team_later`.
  `TEAM_SEATS`, `TEAM_ROLES` and `TEAM_SEAT_TASKS` also left-join `trial_seat_grade_reports`
  on the counted `o.trial_id` (only for `outcome_class = 'scored'`) and `trial_seat_grades`
  on `(grade_trial_id, seat_name)` when `sgr.status = 'ok'`, never reading `sgr.detail`.
  Together with root `tm.activity_state`, each counted scored trial falls into one of five
  counts (`seat_scored_count`, `seat_used_ungraded_count`, `seat_not_used_count`,
  `seat_unknown_count`, `seat_conflict_count`) matching `seat_grade_resolution.py`, while
  `seat_score_mean` averages only `used` + finite `ok` scores (preserving `0.0`);
  `["team_seat_tasks"]` stores aligned `mean.seat_score` and `seat_score` count vectors
  alongside `task_indices` and aliases hidden task keys identically.
  For Standard and Model groups on benchmarks and datasets, the startup pass requests
  a rebuild when a board has a `["team_seats"]` part and lacks `["team_roles"]`,
  `team_comparisons` or `team_seat_scores` in `["board"]`.

On Standard and Model boards for benchmarks and datasets, `["team_roles"]` keeps
`appearances` separate from `matched_substitutions` (STA-1840-B). For a match, both
configurations must have the same seat names and differ in exactly one runtime after
`team_lineup` normalizes the seats. Each public roster must agree with its eligible scored
trials. A missing or mixed lineup or a change in any other configuration field rules out a
pair. The build compares the public configurations and, separately, the scored trials'
`evaluation_config` records, including environment and judge. Public judge settings must
match regardless of sample counts or display order. The build sets aside the derived
public `digest`, the lineup's `model_name`, and `seats` and `lineup_digest` in `agent_options`.
It keeps the private records out of the parts and skips pairs whose changed seat
fails the seat name checks above.

For substitutions, the build takes the first 200 complete team configurations
with planned seat hints in ascending board key order. It sends their full trial
lists to the scored input query. This limits the search to at most 19,900 possible
pairs. It visits matching setup groups by their first eligible key and pairs within
each group in key order, stopping after 200 matches across the board. A later
configuration or pair can therefore be absent even when it would qualify.
The limits do not apply to role appearances or seat rollups.

For each of `reward`, `cost_usd` and `wall_seconds`, a task counts if both configurations
have the same nonempty set of scored versions and at least one finite value for each
version. The build averages the values within each version, then gives each version
equal weight in the task mean. The pair names the changed seat, counts the fixed
seats and gives each measure's shared task count,
mean for A, mean for B and delta (B minus A). A measure with no such task drops out,
and a pair with no measures drops out.

`TEAM_SEAT_MAPS` uses the same sample, seat limit and board-wide join budget as
`TEAM_SEATS`. It counts available whole-seat projections on scored runs once per
configuration and root trial. It skips compressed documents and those over 2,048
stored bytes. A compact summary may omit a map even when the seat has a scalar
call count. For each stored skill or MCP server map with a recorded call count,
the query takes up to 15 names by call count. It sums those retained
calls by configuration, seat and kind and keeps up to 15 names again. Both rankings
break ties by name in C collation. A name outside every trace's top 15 can miss the
list even if it was frequent overall.

`skill_names` and `mcp_servers` count calls to each selected name across the eligible
maps, including traces where the name missed the cutoff. Names that fail the seat
text checks or change when stripped go into the totals for omitted entries.
`skill_names_other` and `mcp_servers_other` give the remaining calls (`other_calls`)
and omitted map entries (`other_count`). A name omitted in two traces counts twice.

The document includes the team parts. `document_parts` leaves the values parts out of every
document read, and `assemble` and `assemble_text` omit the values and `first_view`.
`_stored_digests` does list the values parts, so a rebuild deletes one its document no longer
gives, and a worker from before this change deletes them all. A judge pairing has no `cells`
and stores neither.

Leaderboard evidence lives beside those document parts as `["pageEvidence", <page_id>,
<row identity>]`. The refresh replaces only this namespace and a document refresh leaves
it alone; document assembly and the board's all-parts subscription exclude it. A detail
subscription is allowed only for the board of the exact coverage-versioned page the
viewer can read, and a changed page id cannot reuse its former grant. Each page row
carries the existing part digest: REST reads the page and parts in one database
statement and rejects a mismatched digest; a pre-digest page keeps the old count check.

Assembly puts each split section's rows in part-name order, and every reader joins them
by key. For each board or judge pairing, the web client (`assembleBoard`) merges
`["board"]`, appends each non-`board` keyed part (`keys.length > 0`) to one call-local
array per section without replacing earlier entries, and assigns any other document part
directly. It then sorts each keyed section by full part name, keeping arrival order for
ties, and flattens its rows into that section.
A run group's key is the shortest prefix of its configuration digest that is unique
on the board, at least eight hex characters (`c7e389498`). A rank change or a new run
group therefore renames no part. The longer keys make APEX's REST read 2.3% larger
(17.39 to 17.79 MB).

Measured on 2026-10-28 on a production copy (APEX's public group, 8 run groups over
240 tasks): the board is 1,926 parts, 13.0 MB stored against 17.4 MB as one document,
the matrix 0.8 MB against 6.8 MB as rows. One changed trial rewrites 4 parts, 1.1 MB:
its cell part, its task's field part, the matrix and the board-wide part. Split by
measure and run group instead, the same trial rewrites 10 MB. A refresh with nothing
changed writes no part. The REST read of the assembled document takes 0.25 s, as it did
stored whole. The migration splits stored documents in SQL, with md5 digests and the
matrix in row form, so each board's next refresh rewrites its parts once. The downgrade
puts each document back on its row, with the matrix as rows.

Since 2026-12-09 the REST read (`/custom-benchmarks/{benchmark_id}/analyze` and
`/datasets/{dataset_id}/analyze` alike, through `_served`) decodes the board-wide part into
Python objects on every read and the `tasks` part when a task or case is hidden.
With hidden tasks it splices off the event loop, decoding `team_seats` to remove
step rows. The other parts stay text, with at most
some string literals decoded. `read_texts` reads each part
as `content::text`, and `assemble_text` splices those texts in `assemble`'s order. The
board-wide part gets the viewer's `regrades`, `judging` and `invented_claims` in `stats`, its thin sectors trimmed,
and loses the empty list it keeps for each split section with parts, so no key repeats. Any
other part is edited as text: a hidden key in the part's own name (a cells
part's task, say) is swapped where it is quoted. Every hidden key is an `org/name`, so a part
with an escape, or a `/` outside its own name's keys, has every string literal holding a `/` or
an escape decoded and compared, and no way of writing a hidden key hides it. Before, the
read decoded every part and copied the whole document to alias hidden tasks, even with none
hidden. It then encoded the document again, all on the API's event loop. On 2026-12-09 that
held the loop for one 4,137 ms step (1,047 ms of it garbage collection) on RandomBench's board
(6,172 parts, 36.7 MB). The short requests in flight with it took 6.2 to 6.9 s and finished
with it. On a synthetic board of that size, timed on a laptop with no database, decoding,
assembling, copying and encoding took 422 ms. Splicing the texts took 18-26 ms with no task
hidden, 45-51 ms with 5, 51-57 ms with 100 and 68-74 ms with all 362, each equal to the old
read's document. The body is 8% larger, because JSONB text keeps its `", "` and `": "` spacing.

## Reading a board

The viewer check is one function, `viewer_reads_all` (`stored_leaderboard.py`): the
viewer must read every trial (the trial-set rule) and see every run (the leaderboard's
run rule). The board refuses a viewer who fails it; the leaderboard's stored page
instead falls back to the live computation, and also falls back when the viewer cannot
see a task in `task_ids` and the board would alias it. Since STA-1292 the REST reads of
Standard pages (including missing partition checks), group summaries and Model groups
accept the same `public_history` as Analyze. Run scores checks counted versions separately.
Dataset pages keep their existing task check. Of a Zero page's keys, `bench:open` alone takes
`public_history` (STA-881, [Stored page keys](zero-display-sync.md)). `boards_viewer_reads` asks
the trial and run rules of several boards at once (STA-1240). `viewer_may_read_stored_page` asks all
of it together, for the REST reader and the groups summary: the
viewer must see every run in `named_run_group_ids` and no run of the benchmark the owner
does not (`viewer_sees_no_extra_run`). `stored_groups_summary` validates every saved group's
stored default row and coverage first, then calls `viewer_may_read_stored_page` once over the
combined `StoredCoverage` union (`_union_coverage`, using each row's `trial_ids` when its
`page_trial_ids` is null, with `include_history=True`), returning `None` if any group is
missing or refused (STA-1229). For the reverse direction, a regrade on a task version the
owner cannot read does not count on the stored page, which is the owner's build, on any
lane, even for a reader who may read that version. Conversely, when the owner's evidence
includes a regrade on a task version (`ran_task_id != slot_task_id`, STA-1554), every
saved non-legacy benchmark group's `task_ids` includes that executed version on both full
rebuild (`_refresh_group`) and recount (`_recount_groups`), so both REST
(`viewer_may_read_stored_page` on group pages, missing partitions and group summaries) and
Zero (`analyze_page_keys`) refuse that owner page to any reader who cannot see the
version, on every lane; an admitted private version on the group's own tasks was already
covered in `page_trial_ids` and `task_ids`, and the score worker's start-up pass asks a
recount pass (`ask_regrade_coverage_rebuilds`, after `backfill_task_totals`) for any
stored non-legacy group page missing an owner regrade task id, so pre-change pages pick
them up once without waiting for another event.

**Which runs a page names.** A saved group's page names every run its owner sees
(`_named_runs`), also when the group compares selected runs only, because "Run group not
selected" counts the attempts of the others (STA-1532). So a reader, or an operator, whose
leaderboard does not count one of the owner's runs, whether private, on a draft or on a
generated task not yet approved, gets the group's page, and the groups summary, by a live
read that counts only the runs they see, on every lane. The owner and a reader who sees
every run keep the stored page. A live published benchmark's owner page leaves such runs
out, so its readers keep it too. A page stored with the shorter list gets the full one at
its owner's next pass.

Round completion on a Standard saved group reads that group's stored page in
`analyze_group_stats` too (2026-11-27, `round_completion._gap_page`): every row and the
page's `task_keys`, through `stored_leaderboard_page` with no limit, while the page is
built and settled for the caller. It is not Building, no change is queued or marked for it
(`scores_updating`), no score projection has failed (`scores_stale`), and it holds
`task_keys`. Any other state scores the page anew (the owner's fold once settled, else live,
above), so a marked board never plans a round from old rows. A gap read from the stored page therefore still lists as missing a
task covered only by a regrade on a version the owner cannot read. A marked, updating or
unbuilt board is scored anew, live for anyone but the owner, so it counts that regrade for a
reader who may read the version. On
production (read-only, main 419993ebef, 2026-11-27, 3 warm runs each) that stored read
took a median 0.19 s and the live build 5.21 s on the 258-task saved group 277101e1 of
benchmark 5253b9ff. `task_keys` is a field of `BenchmarkLeaderboardPage` that no response
carries: the task ids its rows were scored over, in the order the group saved its tasks.
They can name a member the reader may not see, so the model excludes the field from every
dump.
`_keep_page` writes it into a Standard group's page row beside `evidence_board_id`, and
`backfill_board_sections` marks and rebuilds a group page stored without it, once. A
dataset group or model setup page does not store it, as nothing reads it there. Zero syncs
the stored `page` whole, so that row's `task_ids` also hold every id in `task_keys`. When
the owner cannot read a saved task version, a key names another version of its family. A
viewer without the required task key receives no page through Zero. On every lane,
REST checks coverage separately and may still serve a stored page for public history
(STA-1292). A row that gains an id this way gets a new
`page_id`. The gap never reads an attempt's `completion_seconds`, the one field the stored
page fills and the completion read's live build leaves empty. Model-group round gap and
completion (on a benchmark and on `Yours`/`Public` dataset audiences alike), plus Community
benchmark model-group campaign conversion (`round_completion._model_gap_page`, 2026-11-28),
read their setup's stored model page whole (`_stored_model_page`, `limit=ALL_ROWS`, with
`task_keys` from `setup_families`) while the page is settled (`not (building or
scores_updating or scores_stale)`), readable (`reads_stored_setup`), and matches the
caller's current task count and evidence keys, else scoring the setup anew (fold or live,
above). The custom benchmark Standard round-gap and completion routes and the custom/dataset
model-group ones log `reason=round_gap` when they score live (a benchmark's other readers log
`viewer`). Since 2026-12-12 (STA-862), public dataset Standard completion and Library campaign
conversion (`round_completion._round_gap` -> `_stored_round_gap`) also read their settled
stored board whole in one snapshot (`stored_dataset_leaderboard(..., missing_limit=ALL_ROWS,
section="progress", require_settled_public=True)`), checking in the same snapshot that no
pinned member is missing or non-public (`_has_hidden_pinned_member`), no direct or returned-fork
score is queued (`_dataset_queued`), and no board mark is pending (`_has_board_mark`), so a
drain racing between `marks_of` and the read cannot serve an unsettled board, a partly hidden
earlier round cannot shift `incomplete_offset`, and a concurrent rebuild cannot tear
missing-task windows; when building, updating, stale, marked, queued, or holding any non-public
pinned member, `_round_gap` reads the full gap in one live `dataset_leaderboard` progress
query, slices the preview and logs `leaderboard_live_read reason=round_gap` (normal dataset leaderboard reads
keep `require_settled_public=False` unchanged). Custom and dataset groups are both scored by `group_page`,
so every row of either lists evidence in the group's saved task order. `_keep_page` marks
each page it stores with `saved_order`. A custom or dataset group page without that key may
still list its keys and evidence in task id order, so `backfill_board_sections` has it
rebuilt once; while its board is marked, the round gap builds live. A model setup page
carries the key too and is not rebuilt for lacking it, as model groups already followed
saved order.

`GET /custom-benchmarks/{id}/analyze?group_id=&partition_id=` returns `computed_at`,
`scores_updating`, `scores_stale`, `board` and `judge` (`AnalyzeBoardRead`; the two
documents stay open mappings keyed by the registry). It reads the stored rows and
calculates nothing but the viewer's `stats` (`regrades`, `judging`, `invented_claims`). The
first two come from the one `visible_grades` read, which holds only the grades the viewer
may read (`job_visible_to`, `trial_visible_to`), as the leaderboard's grade counts do, so
another user's private grade of a run is neither shown nor counted. A group the benchmark no
longer saves is a 404. The read, its `/status` and its `/new-trials` select one partition
the same way (`_checked_group`). A missing or empty `partition_id` admits every built row of
the group. A named one admits that partition's built row. With no built match, every marked
row of the group is a candidate, even on a named miss, and the selection is pending. One
candidate is selected without a default lookup (STA-863, 2026-12-15). Several candidates
read each one's board-wide part. The first by partition ID with a truthy `group.default` is
selected, else the first by partition ID. A viewer who passes `viewer_reads_all` over the
selected board's and the judge's trials and runs together gets both. Since STA-1296 (2026-12-22)
one who fails it is checked over the board alone: passing gives the board with no judge
(`judge_board_id` and `judge` null), failing gives a 404. Before, a judge covering one hidden
run refused every group's board. A pending or unbuilt selection
reads as `building` on status, and the board and new-trials reads answer it with a 404.
The two flags cover the board's and the judge's trials and every current member's task the
group compares, trial or not, as the leaderboard's flags cover its member tasks.

`GET /datasets/{id}/analyze?group_id=&partition_id=` returns one dataset group's board in
the same shape, with the public groups' pairing. `group_id` is required. A public group is
served to any signed-in viewer and a custom group to its creator only; an unknown dataset,
a group the viewer cannot read ("no such leaderboard group") and a group with no board
stored yet are each a 404. A viewer who cannot read every trial the board covers is refused
(`authorize_trial_set`); one who reads those but not every trial the pairing covers gets the
board with no judge (`_checked_dataset`, STA-1296). A public board stores no run, and a custom
board's runs are its creator's, its one reader, so the run rule (`visible_run_scope`) does
not apply. `scores_updating` and `scores_stale` cover every task the group compares, as a
custom group's flags do.

A model setup's board reads through the same routes with `settings_id=` in place of
`group_id` and `partition_id` (2026-11-02); a read names exactly one source
(`AnalyzeBoardQuery`, 422 otherwise). It is served under the setup's leaderboard rule:
for a benchmark setup, a reader of the benchmark who passes `viewer_reads_all` over the
stored row's trials and runs; for a dataset setup, any signed-in viewer of a public setup
and only the creator of a personal one, over `authorize_trial_set`. A setup of another
owner, one with no stored row yet ("no statistics stored for this setup yet") and a
refused viewer are each a 404. Its flags cover every task the stored row compares.
Analyze's Metrics tab follows the [Leaderboard grouping rule](../datasets/custom-benchmarks.md)
in `useGroupingChoice`. A successful opening read uses the saved default unless the viewer
chose a grouping for the same opening audience and setup ID or switched while the read
was pending. A failed read keeps the remembered choice, falling back to Standard if there
is none. On datasets, `leaderboard_models_audience` can select which Model groups to show.
Metrics reads the setup's `/summary` under the Leaderboard's own
query key, and under Model groups draws the setup's board with its own lineup
(`model_lineup`, ids `group:<saved group id>`, matched to the board's rows by their stored `group_id`, which a rename leaves unchanged, or by name on a board stored before it; a lineup saved before 2026-11-03 names each row by its board key, `group:c<prefix of the group id without dashes>` (eight characters, more when two ids share them), and is read as that saved group and rewritten once in the URL and the remembered selection) and no Standard group bar. Before the viewer chooses (2026-12-22, STA-1233), that is while the address and the remembered selection name no rows, a custom board under either grouping and a dataset's Model groups board draw every row of the leaderboard page they read (`boardLineup` in `benchmark-analyze.tsx`), and the board keeps the first 20 it holds, in the page's order. The default is never written; adding, removing or clearing writes the viewer's choice. A public dataset's Standard board starts on an empty `lineup`, which draws every run group. `selected` still holds one row then: the first, or under Model groups the first with graded attempts. It feeds a custom benchmark's Task QA handoff (that row and its ready report) and a dataset's run list, baseline, reports and launch; custom SE Analyze shows the report of the row whose View analysis was clicked. Until 2026-12-22 the board drew that one row too, to show what Task QA received, and Analyze opened on one group of many. The board is drawn once the model page has loaded, and a failed page read shows its error instead of a board.
When the viewer selects Model groups, Metrics and custom SE Analyze show the same
`Manage model groups` panel as Leaderboard. The panel uses the summary even before
the first group or stored board exists. Dataset Metrics offers Yours and Public.
During a Standard fallback the viewer can select a Standard group and partition.
Only switching to Standard exposes the Standard editor, whose group bar also offers `Create
model group` (see [ADR-0063](../adrs/adr-0063-analyze-model-groups.md) for who is offered it
and when a draft opens).

On a custom benchmark, Standard Metrics can open the board from the viewer's
stored leaderboard page while its trial evidence loads. This includes a
Standard fallback under Model groups. The page supplies the group, partition
and score flags. Before the viewer chooses, Metrics passes the ranked rows
followed by the incomplete rows to the board, which keeps the first 20 it
holds. Task QA gets the first ranked row or, if none is ranked, the first
incomplete row. An explicit choice, including Clear, overrides both defaults.
A saved run selects its row in Metrics and stays in the URL for SE Analyze.
With no group in the address and none remembered, a first group whose page ranks nothing waits
for the group list, which may open another (STA-1240).
The board supplies the export. For [Task QA](task-qa.md), Metrics reads
the selected rows' attempts from the stored page or its evidence parts.
A pick spanning pages waits for the missing rows. SE Analyze needs every
ranked row on the current page and the incomplete rows to decide whether
a run belongs to one row. Both reads use the page's keys, separate from
the board's grants (STA-881).
Opening from the split page lets the cold status read wait for the live
subscription under [ADR-0049](../adrs/adr-0049-leaderboard-first-read.md).

The SE Analyze tab of a custom benchmark follows the same grouping and lists the saved
Model groups as its rows. On a custom benchmark with a usable stored setup,
Metrics uses its group IDs and names for the lineup and loads the selected
groups' trials for [Task QA](task-qa.md). SE Analyze waits for the evidence
behind every group, including those with unfinished rounds. A run shared by
two rows contributes jobs and trials to each row's target.
[ADR-0049](../adrs/adr-0049-leaderboard-first-read.md) covers the first read.

Dataset Metrics still opens from the stored page while REST gathers the rows.
On custom benchmarks the REST fallback follows definition and leaderboard notices
while active. A reader without a usable stored setup or batch gets the rows
from REST in pages of 500 until it has `total` (`fetchEveryModelGroup`). It accepts the list only
when every group is there once and all pages agree on `total`, revision and calculation time. If a
rebuild or a score change moves the pages apart between two of those reads, the read fails and the
query client normally retries once. A second change hides the board behind "The model
groups changed while they were loading. Try again." The list is read again on a rebuild notice, a
Refresh, or the live stream's next heartbeat, which re-reads every failed read
([live events](live-events.md)). An answer calculated live has no calculation time. If scores change
between its pages and no group changes page, the list is whole but its scores and ranks come from two
moments, until the rebuild's notice reads it again. Only a setup of more than 500 groups can meet
this. The Leaderboard tab pages them 50 at a time.
If a custom benchmark's saved lineup names a group the stored page lacks, "Load the remaining
pages" shows until REST answers. In both groupings, custom
SE Analyze shows a launch control to an operator or to the submitter of every run the row
pools, including the runs behind graded attempts from incomplete rounds. Mixed or unknown
submitters withhold the launch control. Authorized report controls use the report's own
read rule. The API authorizes each launch against its target.

For viewers without operator access, custom SE Analyze reads each pooled run's submitter from
`runGroups.activityForSource`, which syncs no summary (STA-1217). It waits for
pending Zero delivery. When the list cannot answer, GET /custom-benchmarks/{id}/analyze/owned-run-groups checks
current benchmark read access and returns only IDs from that benchmark submitted by the
caller. Both reads cover Docker, GKE and GCP Batch groups. Metrics starts no ownership
read, and the public dataset's SE Analyze gets submitters from its own run candidates,
which it pages from GET /run-groups.
On 2026-12-13, the previous per-run detail read started 185 overlapping requests on
RandomBench. API logs captured SQLAlchemy QueuePool timeouts in the same window (STA-919).

SE Analyze reads report histories for jobs through `analysesQuery` (STA-1242).
The browser combines nonempty job targets queued in the same turn by the same
viewer and query client. Each row keeps its own cache key, invalidations and
cancellation. A later read starts a new batch even while the first is pending.
The server returns reports that name any requested job, newest first. The loader
keeps that order for each overlapping history. The row still matches the entire
job and trial selection before offering a report. For a 400, 403, 404, 413 or
422 response or a report schema error, each active row retries separately.
Server outages do not trigger this retry. Comparisons and paged benchmark history keep their own requests.
On custom benchmarks and datasets, SE Analyze shows the collapsed benchmark
history list even when there are no reports (STA-1288, ADR-0049). Opening it
enables the read. Closing it pauses reads. A 401, 403 or 404 hides cached
reports and the empty notice until a successful read.

On SE Analyze, the run and model tables and both report histories keep their column
headers visible on narrow screens. Scroll sideways inside a table to see more columns.
Each report history sizes its scrolling area to the header and first four rows.
Scroll within the history to see older reports.
The report picker and actions wrap together. Open and resolved issue counts
stay visible when the reader folds [Issues](../strategy/ge-analyze-implementation.md).
When a run's newest analysis is not ready and carries an error, the error renders
in a focusable bounded scrolling region (`max-h-40`, `tabIndex={0}`) above the
run's report history and report.

Under Standard on a custom benchmark, SE Analyze keeps its rows and the open report while a
rebuild's new page loads over REST (2026-12-23). `useKeptRows` lists the rows of the new stored
page, which Zero sends only to a reader holding its key. A row with the same `evidence_digest` as in
the last full page keeps that page's trials, so its report and launch controls stay. While
the page loads, a kept row's target may get narrower than on the last full page, never wider: it
names its whole run only if it did there and the new page still holds every row, else its own jobs.
Trials the rebuild added to that run from another row are not known until the full page answers. A
changed or new row shows its name and new count, and Loading… in place of those controls; its open report
closes until the full page answers. A run group or attempt the reader lost therefore leaves with the
rebuild. Report histories are read again as each rebuilt page arrives, so an unshared or deleted
report goes once that read answers. The last full page is forgotten on a withdrawal, on another
group, partition, page of rows, benchmark, account or role, on Refresh, and when the read fails or
is refused. Then the tab shows its loading or error line with no rows. A first visit waits for the
full page as before. Custom Model groups wait for a complete setup after a rebuild.

An open SE Analyze report follows its row in the viewer's setup across edits to other
groups. Its report files stay selected across a sibling edit or evidence reorder and resume
after a Building page only for the same row, trial evidence and report. A settled page that
omits the viewed row or a saved setup with no groups dismisses the report. Task QA's handoff
names the ticked groups. A setup with no saved group, one whose saved
tasks are unavailable, no stored board or one the viewer may not read shows Standard with
a note saying why. Refresh checks the setup summary and active Model rows query.
In Metrics it also checks the setup's board. Metrics
also asks for a refused setup's board by itself, once each time a board of the benchmark or dataset is stored
(`leaderboard:<id>`), so a trial made private shows Standard only until the setup's own board is stored again
(STA-1543). A setup that stays refused keeps Standard and the note. A viewer who has picked Standard since stays
there, and nothing is asked for the setup.
Under Standard, Refresh also reads the group list, once per click (STA-970). On a dataset, the summary
is read only after the saved opening view answers; until then Metrics shows "Loading stored
statistics…" and draws no board. While Model groups is deciding or on screen, Analyze
starts no Standard summary, definition subscription or page (`standardComparisonEnabled`).
A Standard selection or a real fallback starts them. Under Model groups the hidden
Standard group's loading, empty ("No graded attempts in this group yet.") and error
lines are not shown.

On a dataset, Metrics also shows Standard when it falls back from Model groups.
If the selected group is listed but its page read fails with no usable data,
Metrics says it could not load the comparison. When the reader can retry,
Refresh requests that page in place of the analysis candidates. Another click
while the retry runs leaves it in progress. A refused group list takes priority.
After a page refusal (401, 403 or 404), a returning replica alone cannot restore
the cards. The page needs a successful REST read. A replica can cover a 503.

Both reads assemble the document from its parts. `GET .../analyze/status` (custom
benchmark or dataset, same parameters and the same read rule) returns the board's and
the pairing's ids (`board_id`, `judge_board_id`), `computed_at`, the two flags, the
viewer's `regrades`, `judging` and `invented_claims`, `replicated` (whether Zero serves this viewer the board and its
pairing, see "Delivery through Zero") and `building` (the board is only a placeholder, or
the read named a partition no row holds yet while the group has a marked row: a saved
group's page names its partition before the rebuild stores it, so the read answers on that
row and the page waits for its parts, drawing none of them). `scores_updating` is true while the score queue
holds a change for a task the group compares or the board carries a mark. The stored
`analyze_group_stats.scores_updating` follows the mark too (`stored_page_mark_flag_*`
triggers, migration `6e1b9d4a7c25`, updated in `c4f8a1d7e2b9` to call
`settle_campaign_keys_for_tx(txid_current())` before locking stored-page rows): it flips when a mark is inserted or deleted, never on
a bump of its digest, so the published `leaderboardPages` row says updating to every viewer
Zero serves the page, and the page shows the flag it receives.

Metrics sends `include_refusal=true` on a saved setup's `settings_id` status read, for
custom benchmarks and public datasets. If the setup is readable and has stored statistics
but a covered trial or run is unavailable, the status returns HTTP 200 with
`{"kind":"refused","detail":"Trials unavailable"}`. The browser client raises the same
source-specific 404 error for the query cache and the Standard fallback note, without a
failed network resource. Status reads without the flag and the board and new-trials reads
still answer that refusal with HTTP 404. Other authorization failures, missing setups or
statistics, and Standard group reads keep their existing status and body.

The page reads the status once per group, partition, calculation time and the shown page's
`scores_updating`/`scores_stale` flags (a queued or failed refresh flips only the flags), again when
Metrics reopens more than 30 s later (the app's usual query staleness), on Refresh or a
group save; it sets no timer while a board updates. When
`replicated` is true and a Zero client is mounted, it subscribes to the board's first view
(`useZeroBoardView`, below) and the pairing's parts (`useZeroBoardParts`) and assembles
them (`assembleBoard` in
`web/src/data/analyze-board.ts`, which needs no copy of the split list), adding the
status's `regrades`, `judging` and `invented_claims` (`viewerStats`). A REST board gets the same
three from the status too, since its own read follows only `computed_at`. A report published,
projected or deleted moves no part, so the page also reads the status again on the source's
`benchmark_analyses:` subject, which a projection or deletion sends to every board counting a run
the report assessed, a dataset board counting another owner's run by task included. A part the server rewrites redraws the open page. Any rewritten part,
and the mark appearing or clearing (not its time), also makes the page read the status again (a refresh can rewrite only the task list),
because only the status carries the calculation time, the flags, the regrades and the
judge pairing's id, and Export keys its trial read by that time; a dataset board has no
score source version to prompt it.

The rows also tell of a build. Every rows answer the page compares names the stored board it stands
beside (`board_computed_at`), and the status names the board it describes (`computed_at`). When the
rows' board is newer, the page reads the status once for that board (2026-12-24, STA-1544). Older
rows ask nothing. The comparison holds with the live copy on or off. So a build is also read when it
lands as the live copy stops or starts, before the first rows of an opening page, while a board that
starts over (below) reads its status, or behind an answer the query cache still holds. Until then the
page compared rows and parts only with the ones before them, and such a build stayed unseen until
the next one.

- **Who names it.** A stored page names its own time, in the REST answer (`answer_from_store`) and
  in the live copy (`pageForRead`). The readers' Model groups page is stored after the owner's
  board, so it names `owner_computed_at` (`reader_stored_page`). Rows scored live name the stored
  board's row: a model setup's from a read they make anyway (`model_group_page`), a dataset
  group's from one read by primary key (`dataset_group_page`). A stored page's JSON does not hold
  the field (`_keep_page`). A reader who may read the rows but is refused the board also gets that
  time, and no figure.
- **One read per build.** The page keeps the build it last asked for and the status key it asked
  under. While a status read runs it waits, and compares again when the read ends. Parts and rows
  tell of the same build, so whichever comes first asks and the other does not.
- **No new time over old figures.** Stored parts carry their digests, and the page keeps the ones it has
  when the live copy's server stops. The status names the canonical digest of the board's delivered parts
  (`parts_digest` from `view_parts_digest`: `v1:` over `["board"]`, `["tasks"]` and judge `["board"]` for
  first-view boards, where `["board"]` already hashes `first_view.later` covering `task_values`, `task_field`
  and `tool_names`; `w1:` SHA-256 over all document parts for legacy boards without `first_view`). While
  delivered parts do not match `parts_digest` and are not already ahead of an earlier matched status (`outrun`),
  the page draws none of them and shows neither notice from their mark. It reads that build's figures over REST,
  once per build, and reports the fallback reason `mismatch` (`useReportFallback`). The board already drawn
  stays, under its own time, until those figures arrive.
- **Back to the live copy.** The page draws from the parts again as soon as their digest (`viewPartsDigest`
  or `wholePartsDigest`) matches `parts_digest`, with no extra status read. A rebuild that moved the time
  and no part keeps the same `parts_digest`, so the page stays on the live copy with no REST figures read.
  Parts of a build older than the one the status names carry another digest, so a live copy that catches up
  one build at a time is not drawn until the last one.
- **Rows that name no board** (none is stored, or the API is older than the field), and rows whose
  board's status is refused, follow the earlier rule (2026-12-23, STA-1034), over REST only: the page
  reads the status once when the rows' time changes. Rows with no time count the time they were read.
- **A rebuild that changed no figure** keeps its time. Over REST the page then reads the status
  once when the rows stop updating while the status still says scores are updating or a run is in
  progress.

The page reads the rows again on each `leaderboard:` event, which names the benchmark or dataset
and not the board. So one rebuild costs each open page one status read, and another board's
rebuild none. A published benchmark's shared answer is not asked for at that event, whether drawn or
still being prepared: its status moves in the same row as its parts, so the rule about old parts does
not apply to it either. A Standard custom board does not use the rows' name: its rows' read time is part
of its status key (`revision`), so it asks once per event, and its parts ask nothing more once the
status has named their build. Beside old parts its figures key leaves `revision` out, so a build is one
figures read there too.

An ask from the parts or from the rows waits for a status read of that board already running, which
may answer with the old build, and then reads once, however many asks waited (`refetch` in
`useAnalyzeBoardStatus`, 2026-12-24, STA-1034). Until then an ask made during a board's first
status read joined it, and the page kept the old figures with "Scores are being recalculated". An
ask whose board the page has left by then reads nothing.

Since 2026-12-23 (STA-1392, [ADR-0089](../adrs/adr-0089-analyze-first-view-parts.md)) the page
draws from the first view and reads the rest later. `useZeroBoardView` returns a board's
`["board"]`, `["tasks"]` and `["stale"]` parts, or every part when a built board has no
`first_view` (`isStoredWhole`). Measure ranges and the frontier cards' task counts then come
from `first_view`. The two By task cards, Tools called and the tasks under Where to look need
more, so each shows its title and one loading line (`LaterLine`). A ranking on a measure with no
stored sector cells draws its bars and shows the line where its sector chips go (STA-1506). The first such line to come
within 1,300 px of the screen asks for the later parts (`useZeroLaterParts`); one in
a closed fold does not ask until the fold opens. They are joined (`withLater`) only when the SHA-256 of
their part names and digests is the board's `first_view.later` (`laterDigest`). Opening By Role /
Seat Viability, a breakdown or the comparison picker also asks for those parts when the board
declares `first_view.team_later`. Returning to a selected role or breakdown panel requests the
parts if another group has since become the target of the later request. That digest covers the stored `team_seats`, `team_roles`,
`team_seat_tasks` and `workflow_steps` parts. The client checks both digests against the same delivery.
A result counts only for the parts it was taken of. Until they match, a page that has already drawn
this board's values keeps that board whole; any other page keeps the loading lines.
Later parts still unmatched after `ZERO_WAIT_DEADLINE_MS` send the page to the REST board,
which it then draws whole, and report the fallback reason `mismatch`; later parts that never
arrive go to REST the same way under the read's own reason. When that REST read fails the
loading line says why and the first view stays, except for a refusal, which hides the board.
While REST is asked for one build, its answer for an earlier build never replaces a board
already drawn and never stands in for the later parts. A board kept on screen for the next
build keeps its own ids and calculation time, on the page, in Export and in the Worth analyzing
card; its flags and the viewer's own stats come from the status.
The rule is the same for a custom group, a dataset, a model setup and a shared answer.

The loading lines and the charts share one hook (`useNearScreen`), which measures from the
box the page scrolls in (`scrollingBox`). A chart starts within 400 px of the screen. Until
2026-12-23 the margin was set against the window, which an inner scrolling box cuts off, so
a chart began only once it was on screen. A card with no loading line keeps drawing from the first view's
document after the later parts join, so its chart is not set again.

For a built board with no live document, the page enables the REST document query if
status says `replicated` is false or a required parts read yields to REST. The page reads
the board's parts and any paired judge board's parts separately. Either read can yield
immediately if the replica is unavailable or access is withdrawn. For each viewer and
board ID, the shared reader starts a three-second timer (`ZERO_WAIT_DEADLINE_MS`) once
when the read goes pending. An initial complete answer with no parts leaves the read
pending without restarting the timer. If still pending at the deadline, the read yields
to REST. Live parts can still arrive, and the assembled board takes precedence over REST
data. On 2026-11-07 a cold load requested a 10.9 MB board over REST 8.9 s after it began.

A late REST refusal (401, 403 or 404) replaces even a board already drawn from live parts
and clears the copy the page kept. Other failures leave a drawn board in place, with a
warning if a refetch failed. A refusal stays on screen while
the board is asked again (a new revision, Refresh, a live frame or a remount): until that
read answers, the status read (`useAnalyzeBoardStatus`) and the REST board read each return
the board's last refusal (`holdRefusal`, through `scopeRefusal`) instead of a pending read, so
the page shows the refusal, not "Loading stored statistics…", and a refused model setup keeps
its Standard fallback without reading the model rows again. A read that answers replaces the
held refusal, so a viewer given access sees the board. This holds for custom benchmark, public
dataset and model setup boards (2026-12-13, STA-932: Terra's refused board went back to Loading
at each re-read).

A Standard board stays on screen while a rebuild's new page loads (2026-12-23, STA-1501). On a
custom benchmark the stored page holds it (`metricsPage`), the default group's included: that page
names no group, so `pageGroupId` takes the row's. `useRowLosses` compares each new list with the
last one for the same group and partition: Zero's whole list, or the one page of 50 a REST reader
holds. It skips a page still building or whose source is unavailable. When a run group is gone, or has fewer
attempts, the reader may have lost them, so `AnalyzeBoard` starts over (its `key`) and shows
"Loading stored statistics…" until the new status answers. A withdrawn, removed or excluded attempt
does the same, and so does Zero withdrawing the page. This covers custom benchmark and dataset groups, and
since STA-1034 (2026-12-23) a model setup's board, whose saved groups are compared across stored and REST pages.
Losing a requested evidence part in a complete delivery also resets a custom Model board. No answer read before a loss is drawn after it, though the query cache
still holds it: the count of losses is part of the board's read keys (`revision`), and each loss removes the
benchmark's board reads that nothing shows, so leaving Analyze and opening it again asks anew. A list that
only shrank while Analyze was closed is compared at its next REST read if the query cache still holds the earlier
one, and not otherwise. A custom benchmark asks anew there too, as its read keys
hold the page's stamp, but a dataset group or a model setup shows its cached board until the next status answer.

Since 2026-12-15 (STA-977) each card's display choices outlive a board that leaves and comes back. A
definition mark drops the shown page's Zero key, so `useOwnedZeroLeaderboardPage` reports the row
gone and Metrics unmounts `AnalyzeBoard` until REST answers; before this, every card came back on
its defaults. `BenchmarkAnalyze` now keeps, in memory only (`analyze-board/card-choices.tsx`), fixed
display choices: Chart or Table, All or Lineup, the measure (p50 or p90 included), a task, tool or
server table's order and a Show all the viewer pressed, and Tools called's kind. Agreement with a
reference judge keeps neither its reference judge nor its ROC-AUC, Precision or Recall measure
(`ReferenceJudgeBars` state): a rerender keeps a pick the board still offers, and each mount opens
on the first reference judge offered and ROC-AUC. It keeps the display choices for
one scope (the viewer, role, Zero permission-list generation and revocation time, source, the
Metrics workspace, and the Standard group and requested partition or the model setup and audience)
and one drawn board: the board key (viewer, source, effective partition) and that document's
`board_id`, not the status's. A card reads them as it mounts, and a mounted card looks them up again
in the first render on another scope or board, so it opens there on its defaults. Searches and By
task's picked task are never kept (`useCardInput`): REST can name a task the viewer may no longer
see "hidden task N" under the same `board_id` (see "Rules that hide"), and no field the page reads
says the aliases are unchanged. A mounted card also clears one in the first render on another scope
or board, or once any name it searches or picks from is gone, even one its value does not match, so
a still-valid search or pick can clear: By task's search and pick and the task tables'
searches compare each task's key, full and short name as one tuple, and each stored task row by its
key alone (`taskNames`), so a task whose row is gone clears them even when its names read the same,
as twins named by their keys do; a row that comes back is an addition. Adding a task keeps them if
the full and short labels of the existing tasks stay the same; a duplicate name can change an
existing label, which clears them. Tools called's search compares the names of the kind it shows.
Reordered rows, a name repeated under another configuration, value-only changes and changes the
input cannot name keep it; each input holds the last names it saw only while mounted. The
permission-list generation in the scope is account-wide, so a permission change resets
mounted cards while the board stays open. A 401, 403 or 404 on the drawn board's own reads (the
groups summary, the page and the group read for a Standard board; the model summary and model rows
for a model setup's board), the board's own refusal, or a model setup's rows read settling on 409
because its saved tasks are unavailable (`unavailableRows`), drops the kept choices, so a later
answer opens every card on its defaults; this holds for custom benchmark, public dataset and model
setup boards. Any other failed read keeps them, a rows 409 a retry answers included; a Standard
page answers unavailable saved tasks with 404, which already drops them. A store over a group's
or setup's row keeps its
`board_id`; a dataset group or model setup whose page is gone loses its row, and the row built
later has a new `board_id`, so its choices reset. While a card does not offer a kept measure, as
when a same-board refresh drops it for a while, it shows the first listed one, as before; a task
table does the same for a kept order its measure does not offer (`PagedTable`). That fallback
alone writes nothing, so once the same card, scope and board offer it again it shows again.
Pressing a measure, the shown one included, replaces the kept measure, and pressing an order
replaces only the kept order. Other controls are not among these choices.
The lineup lives in the address (`lineup` on a public dataset board and `model_lineup` on a model
setup's, through `selectLineup`; `compare` on a custom benchmark board, through `select`) and in
the viewer's remembered selection for the benchmark (`rememberSelection`, browser storage), which
fills an address that names none; the viewer's Collapse lineup or Expand lineup choice is kept in
browser storage. The pass line, Show detailed statistics and the Add run group panel are `AnalyzeBoard`
state: they last while Metrics keeps it mounted and open on 0.5 and closed when it mounts again.
The sector axis and term, coverage's line, pass@k's k and switch, and the reference judge and its
measure (defaults: the first reference judge offered and ROC-AUC) are each card's own state: a pick
lasts while the card is mounted, gives way to the board's default while the board does not offer
it, and opens on that default when the card mounts again, as it does after the board's loading,
building or error state.

## Workflow views

Metrics opens Team Comparison when `workflow_modes` includes team. It uses the usual cards,
including configuration TTFT, and draws roster labels from `configurations[*].team`. The selected
lineup opens its roster. The paired-gap tooltips show both runtimes and name the stored match's
changed seat when the pair matches. Other pairs compare their displayed seat runtimes.
The comparison picker offers a pair for each stored matched substitution whose lineups are on the board.

By Role / Seat Viability filters the stored `team_roles.appearances` rows without regrouping
their statistics. Each appearance row displays its individual `Seat score` cell via
`classifySeatScoreAggregate` (`not used` only when all counted instances are `not_used`,
numeric `seat_score_mean` including `0.00` with graded/mixed coverage when scored, and
`—` with accessible `Ungraded` otherwise), with no individual ranking. With filters set, a matched pair appears when the changed seat in either lineup
matches every filter. Matched Substitutions shows the server's per-measure shared task counts,
both team values and their delta. Role and seat team rewards are labeled as team outcomes.
Seat failure rate is startup failures, errors and timeouts divided by stored seat trial count.
Role rows with different harnesses, including a mix of known and unknown harnesses, omit the
read, search and run shares and read-to-edit ratio. Team Comparison uses the same harness
comparison for its shell-derived rankings and keeps the lineup ordering in Tool mix when harnesses differ.

Member Breakdown draws seat rollups, optional named tool-call summaries for skills and MCP,
individual `Seat score` summary and per-task cells using the same precedence (omitted on step
selections so whole-trial seat scores are never attributed to steps),
and per-task means from `team_seat_tasks`. Sparse task indices select the task keys for each
seat's vectors. Older dense vectors use the task positions directly. An independent Step
selector shows stored rollups when the board is multi-step and the selected configuration or
seat has step rows. Rows marked
`is_other` display as Other / overflow and keep their stored selection keys. When REST omits
step rollups for a hidden task, Member Breakdown keeps ordinary seat metrics and omits the
Step selector. A multi-step board without teams calls this Step Breakdown. Trial links take
configuration-level IDs to the existing Trial route. Trial detail and its evidence keep their own access rules.

These views use the authorized board document in Standard and Model groups on custom benchmarks
and datasets, including the shared custom board. A refusal or withdrawal with no replacement
masks team data with the board and clears the workflow view's kept controls. Boards without
team or multi-step mode draw the ordinary comparison on its own.

## New trials

`GET .../analyze/new-trials` (custom benchmark or dataset, same parameters and read rule as
the status) lists the board's trials that no ready report this reader may read has read,
by `analysis_attempts.trial_id`, whatever the report's target. An attempt a retry replaced is never
new (`held_by_a_round`, STA-1226), and the card's total of counted trials leaves it out. `launch_job_ids` and
`launch_trial_ids` name those in runs the reader submitted, or in any run an admin may
read. `resolve_target` lets a launch name exactly those runs, and a public board's reader
learns no other person's job id. It takes 15 to 34 ms on the largest board, 773 trials
(production, read-only, 2026-11-01). The read stands apart from the status, which refires on
every rewritten part. A filed analysis marks no board, since nothing stored changes. A board
still building refuses this read as the board read does, because a pending partition's row
is another partition's board.

The Worth analyzing card (`worth-analyzing.tsx`) shows over the lineup while a trial is new,
and stores nothing. A run group's tasks furthest under the field median come from `cells`
and `task_field`, each printed by its full task name as "scored X, field median Y", a decimal longer while
the two read alike (5 of 207 listed tasks on production, 2026-11-02); its failures from `outcomes`, and its open issues from the reader's own
issue read, because a stored board reaches people a private report does not. Analyze what is
new posts a `jobs` analysis of those trials through `AnalyzeButton`, then shows a link to that
analysis until the count is next read, because `_active_launch` stops returning a run once its
report files. It does not use `AnalyzeControl`, whose list read names every job in a URL capped at
`MAX_ANALYSIS_JOBS`: RandomBench's board holds 773 new trials in 773 jobs (2026-11-01). A launch
itself has no cap. The count is read again when the window regains focus, since a filed report
changes no board and nothing polls.

Rules this sets for users, custom benchmarks and public datasets alike: a trial counts as new
until a report this reader may read has read it, so two readers of one board can see
different counts. A reader who is not an admin and submitted none of the new trials sees the
count and no button.

## Run ends

Analyze runs only when someone starts it, from the Analyze button: a run's end rebuilds its
boards and launches no analysis, on both lanes. Watched groups, which launched an analysis of a
group's unread trials when a pass found no new mark, were removed on 2026-11-21 with their
routes and group-bar toggle (`test_analyze_click_only.py`). Their `watched_groups` table stays,
unread, for one release: Migrate runs before Deploy, and the image still serving in between
reads it on every score drain, so a later migration drops it once this release is live.

`run_ends.py` decides when a run has nothing left going. A score in a run still going holds its
board's score mark and asks for nothing; the run's last job marks every board the run touched
that may count it (`run_jobs`, `run_families`) and asks those owners with `run_finished`, which
ends the rebuild's gap, so a 258-job run asks once at the end. When one commit holds jobs of
several runs, one run with nothing left is enough, and a run still going holds only itself. A
metric re-read (`METRIC_REREAD`) changes no job's status, so only a run with a job whose row is not
one can end (`_decide`, 2026-12-24). A re-read of a finished run marks its own family's boards and
asks within the gap; before, it marked every board the run touched and skipped the gap. Re-reads
queued before they were marked `drain_only` (#4626) still ended their run at each drain, so revision
`e7b30c5d92f1` marks the rows queued from 02:03 to 07:07 UTC that day whose job had ended before. A
run's last job may hold no trial (79 of 356 production runs on 2026-11-01); its end still marks
the boards that count the run's other jobs. Two last jobs can commit
together, and each would read the other as running, so `runs_ended` takes a transaction advisory lock
per run first: the second waits for the first commit and then reads that job finished. A run
the unlocked re-read finds outside the runs already locked for that pass is left going;
`UPDATE job_submissions.status` inserts `score_refresh_queue` through `queue_score_refresh`,
and that write's drain, or a later drain when the row was deferred, closes it. "Still
going" is `unsettled` (`run_group_settlement.py`), the check a rerun makes. It reads each slot's current
execution, so a retry's replacement counts and the job it replaced does not, and reads the public
`status`, because `terminal_status` lands while results still ingest and the score queue fires when
`status` flips after them. It also holds a failed job whose reason the automatic scheduler has yet
to decide on, because `status` flips before `finish` decides (a median of 1.2 seconds later, 220
production decisions on 2026-11-01). A decision that schedules a replacement leaves the run going,
and the replacement's end asks. One that leaves none (92 of those 220) changes no status, so
`schedule_automatic_run_group_retries` asks itself through `ask_after_retry_decisions`, after
projecting the scores its replacements queued (`project_before_locks`). A job in no
run group has no run to wait for, and asks within the gap like any scored change.

The ask itself is not durable: a workflow start that fails after `drain` commits is logged, and only
the next event asks again (production logged none in the 30 days to 2026-11-01). An ask while a pass runs is a signal to the running workflow, so a run finishing at any point of a
pass gets one more, even a pass that ran out of tries, which answers the ask before it fails. Nothing polls, so a pass only runs when a run finishes, a removal asks for one,
or a reader opens a marked board.

## Stored inputs, and a trial scored in a run still going

Beside its parts a board keeps what it counted, as rows keyed by its `board_id` (dropped
with the board row by the trigger that drops its parts): `analyze_board_configs` (one row
per configuration, or per model group as `group:<hex>`, with the evaluation-config digests
it admits and its complete, compared, covered and task counts), `analyze_board_trials`
(each counted trial of a configuration with its task, run group and job, and whether it
is an errored attempt the outcome tables add), and `analyze_board_cells` (a
configuration's `n, mean, sd, lo, hi` per task and measure, before the reward-key rule,
which stays board-wide, so a read applies it). Every whole build writes them after the
parts (`_store_board` -> `analyze_cells.store_inputs`), for Standard, dataset and model
boards alike, and a built board that has none is marked once at start-up (one whose
document names no configuration stores none and is skipped: 4 on production, 2026-11-04),
like a board
missing a section. The page still reads the document. A
write touches only rows whose values moved (2026-11-04): a trial row updates when its task,
run group, job or attempt flag changed, a cell when its `n, mean, sd, lo, hi` did, and only
cells a recalculation left out are deleted, so a rebuild of an unchanged board writes none.
`write_cells` reads the configuration's stored `(task, key)` pairs, leaves out the ones it
just calculated, and deletes the rest by key through the primary key, sending no delete
when none is gone (2026-11-12). Since 2026-11-13 it always covers the whole configuration: the task scope and the changed-task list served only the removed mid-run build. The delete used to take the kept list and join it. A
prepared statement's generic plan does not know the list's length, and which join it picks
turns on small differences in the table's statistics. Production picked a hash join: 4,075
runs at a mean 17 ms over six hours (Query Insights, 2026-11-12). A copy of the same data
picked a nested loop, which compared every cell with every entry: 4.5 s for a group of
10,930 cells and 28 of a rebuild pass's 42 s, to delete nothing.

Three inputs the board used to derive from raw rows are projected with each trial:
`trial_outcomes.failure_class` (`agent`, `grader` or `system`, of a failed trial only, by
`board_inputs.class_of_failure`; the job's failure reason is a watched column of the score
trigger), an `agent_failure`
row in `trial_metric_values` (1 for an agent failure, 0 for a scored trial, none for a
void, unscored, grading-failed or system-failed one) and, on a run's root trial, `retried:<usage key>` and
`retried_attempts` (what its earlier attempts spent and how many there were, so a task
whose retry recorded no usage still counts as retried). `BASE` reads none of these rows as a
measure, because it reads a stored row only for a registry key or a `reward:*` dimension, and it
takes `agent_failure` from `trial_outcomes`. `board_inputs.py` holds these as pure functions the projector and the start-up
backfill (a few hundred rows a commit, no re-projection, no board marked) share. The
backfill skips a row another writer stored after it read the row missing (a second
start-up pass against the same database, or the live drain), so the pass goes on to its
later start-up marks. It sets no class: `queue_failure_classes`, a later step of the same
start-up pass, applies `class_of_failure` to every stored failed outcome and queues each
family holding one stored under another class or none, so the ordinary drain re-projects it
and marks its boards (STA-1222; 1,530 of 1,996 failed outcomes in 469 families, 2026-12-22; STA-1512:
164 of the 466 classed `agent`, in at most 109 families, 2026-12-23).
It selects the five facts the rule reads from each payload (the recorded phase, code and message, whether an agent
window is recorded, and whether the agent started), never the payload, since every worker start reads them all.
A corrected family no longer matches. One an older worker projects after the pass waits for
the family's next change or a worker restart.

The backfill's last step corrects stored call counts (`_backfill_call_counts`, STA-1232). It finds
each trial of a `CODE_MODE_MCP` harness stored with `tool_calls`, which every read trace has, and no
`mcp_calls`. Before STA-1232 a script was one tool call and its MCP calls were unknown (5,022 trials
in 962 families on production, corrected 2026-12-22; Tool calls was short on 2,274 of them). Before
STA-1306 a read trace that ran no script had neither MCP measure (124 trials in 108 families, 52 of
them scored, 2026-12-22). Fifty families a commit (`FAMILIES_PER_COMMIT`), it takes their score
locks, reads their stored traces and writes `tool_calls`, `mcp_calls` and `mcp_servers_used` as the
registry now counts them. Unlike the steps before it, it marks boards: those that may count a job of
a corrected run with a scored, eligible outcome, a regrade's included, since the cards average only
those. A run without one has its counts stored and marks nothing. No trajectory file is read again
and no family is re-projected. A corrected trial no longer matches, so a later start writes nothing.
A trace whose MCP calls stay unknown is read at each start, and nothing is written or marked for it.
A trial an older worker projects after the pass is corrected, and its boards marked, at the next
start.

A scored trial changes no board in its own transaction: the drain marks, and the owner's
rebuild pass builds. While the trial's run still has a job going, the mark is a `score`
mark, whose value gathers what each job changed as (task org, task name, digests); the
digests are the new projection's and those of the outcomes it replaced, so a trial re-keyed
to another digest (`completed_rounds.rekey_recent_trials`) names its old configuration
too. That mark asks for no pass (2026-11-17): it is written held, and the run's end asks
once. A pass that runs anyway hands each board its changes (`analyze_parts.SCORED`), and
`_document` then holds the board, for Standard, dataset and model boards alike.

**A board under a score mark keeps its statistics until the run ends (2026-11-13), and
since 2026-11-17 its stored leaderboard page too.** No pass runs for the run's scores, so
the stored page, the row's page columns and the public listing's parts wait for the run's
end, or its pause once nothing it launched is still going, and a board not yet built shows as building until then (`_build_pending` counts a held
mark), except a saved group's partition missing from its built default page, which answers its
404 (STA-148). A pass that an event elsewhere starts during the run (another run's end or a
removal on tasks the board does not hold, or a save of another group) still computes a
held board's leaderboard page and selection and stores the page; `_document` returns no
document for a built board and `_store_board` leaves its parts, trial ids and
`computed_at` alone. The same events on the board itself build it whole: a run's end or a
removal on one of its families marks it `data`, and a save of its own group marks it
`definition`, either of which outranks the held `score` mark. The run's last job sets a data mark (above), and that
pass builds the statistics once. The Analyze page says so while the mark is a score mark:
"A run is in progress. These statistics are calculated once, when the run finishes." This
holds on every execution lane, since it reads only stored trials and the run's job states.
Until 2026-11-17 each scored job asked for a pass that rebuilt the held board's page, and a
board with no build yet was built whole at its first score: one 147-task run on RandomBench
made 16 passes in 42 minutes. The hold's reason: on a 166-job run a score landed during every
pass, the mark never cleared, its list of changes grew (38, 39, 40 across three reads) and
the board showed "Scores are being recalculated" for the whole run.

A board is held only while a run that ran one of the changed tasks is unsettled: a job still
going, or a failed one awaiting its automatic retry, not counting a paused group's queued
jobs (`run_group_reruns.run_going_on`, which reads `run_group_settlement._unsettled`), and only a run with a trial the board's builder counts (`BoardSource.counted`, 2026-11-13, issue 1830): a run the board cannot count never marks it at its end, so holding for one would leave the board held after a lost run end. A run holds from its first counted trial, since before that nothing of it is on the board; a score mark that outlived its run, as one gathered under
a stronger mark can, builds whole on its next pass, so no board stays held after its run.
The unit is the whole run (2026-11-13, decided in review): a board is held for the whole of
any run that scored one of its families, including a run on another benchmark or model
setup that shares that family, and also while that run's remaining jobs are only on tasks
the board does not hold. It is built at that run's end, which marks every board holding a
family the run ran. This applies to every lane, and no time limit is set on a hold.
That question is one statement: the runs that ran those tasks are matched in the same read
that looks for their unsettled jobs, so a task's past runs are never listed first.
When two runs overlap on a task, the end of either builds the board with the other's scores
so far and removes the notice, and the other's next score holds the board again. A board
many owners run on is therefore never held from one run into the next. This applies to every
lane, because the hold reads job status only.
A going run's score mark is written `held` (`mark_boards`, 2026-11-17), so a process's
start pass leaves it out (`OWED`), and a later score keeps it held and asks nothing. Until
then the pass that held a board wrote `held` (`analyze_parts.hold_mark`), and the next
score took it off and asked in its commit; until 2026-11-16 the reads that asked (the Zero
permission pass, every 5 seconds per open page, the stored-page reads and the status read)
left a held mark out too. `hold_mark` now holds only the owed score mark that `clear_mark`
(below) writes from a stronger mark's gathered scores, and only if its digest is the one
the pass saw. A pass
that holds a board does not clear its score mark (`analyze_parts.HELD`), so the notice
stays up between scores; a model setup is still stamped built, and a going run's score
leaves the setup's `dirty` and `updated_at` alone (`mark_setups`), so only the run's end
makes the setup owe a pass. A pass looks for a newer mark among owed ones only
(`_remarked`), so a held score landing during a pass another event started does not make
that pass run again. A score over a score mark cuts the mark's `changes` to one entry per
task family with no digests, as `hold_mark` has since 2026-11-13: a held mark lives as long as its run, so
kept whole the list grew with every score and was rewritten at each one. A pass that runs
for the owner still reads a held board, so a score mark that outlived its run is built
whole by the owner's next pass. The run's end replaces it with a data mark, which the whole
build clears. A run whose last job fails, is cancelled or times out ends the same way. So
does a cancel that settles a run whose last open job was a failed one awaiting its
automatic retry. The cancel changes no status. After the caller locks the groups,
`request_groups_cancel` locks their current jobs in job ID order. With jobs present it
checks which groups are unsettled before stamping the cancellations and records the
current jobs of those groups together (`db.session.ask_at_commit`). The projection before
campaign locks or the outer commit calls `ask_settled_now` to flush the stamps and ask
through `ask_after_retry_decisions`. This keeps job locks ahead of board marks.
What a held board
does not show until then: a run group whose first trial lands mid-run is on the leaderboard
page and in the statistics at the run's end (until 2026-11-17 the page took it at the next
pass), and the row's `trial_ids` and `run_group_ids` wait with the document they describe,
so the "Worth analyzing" count does too. The row's page columns (`page_trial_ids`,
`named_run_group_ids`, `task_ids`, `page_id`) move only with a pass another event starts
during the run, which can leave the page covering trials the document does not: a
leaderboard read is checked against the page's set, a board read against the document's. The status read
says `run_in_progress` for a held board, so a viewer Zero does not serve gets the same
notice, and the rebuild at the run's end reads their status again through the rows (STA-1034). Only
a published benchmark's reader over REST is still told to reload: the shared answer is stored after
the rebuild's event and sends none of its own. Where the replica has delivered the board's
parts, the page takes the notice from them and not from the status read (2026-11-13):
the run's end swaps the score mark for a data mark without refetching the status, and the
build clears the mark while the refetch it starts still holds the old `run_in_progress`,
which would otherwise keep the notice up through the build, or after it if that refetch
fails. The field says only that a run on
some board task is unsettled; it names no run, owner or task. The status read
asks for no rebuild.

**A pause ends a run for its boards (2026-11-17, PR 2149 review).** A paused group's queued
jobs and retries stay unclaimed with no deadline (`store.held_from_admission`), so a board
held for the run would stay held until someone resumed or cancelled it, and the run's own
scores would stay off the board's stored page as long. `_unsettled` therefore skips a
paused group's queued jobs in the two checks the boards use: `runs_ended` (through
`run_ends._closed_runs`) and `run_going_on`, which decides whether the statistics and
the public listing's `analysis` and `measures` parts wait. A paused run stays going while a
claimed job runs or a failed job awaits its automatic retry decision. An owned Batch job
stays open until the worker records it as parked after confirming the reservation release.
That worker commit queues the existing score refresh. The queue drain recognizes a
parked trial the same way it recognizes a job returned to the queue during Pause.
The event that settles the last job or decides the last retry asks once, as a run's
end does: a running job's end or return to the queue, or a failed one's retry decision.
Until this follow-up to PR 2149, each launched job's end counted as the run's end: it
marked `data` every board of the run and asked past the gap, so two jobs running at a
pause asked two whole passes (Codex review, 2026-11-17). The worker returns a claimed job
to the queue three ways: `store.requeue_interrupted_launch`, `store.defer_unstarted_launch`
(which `_stopped_before_launch` calls for a claim the pause caught) and `store.nack` (a
retryable launch failure). In a paused group that job waits on the pause like any queued
one, so `_closed_runs` reads a job queued in a paused group as stopped, as it reads a
finished one. A replacement queued into a paused run with nothing launched counts the
same way. An automatic retry's replacement is queued in the commit that records its
decision, which asks anyway, so the two asks start one pass; an operator's retry into such
a run asks one more pass. Pause commits the group's timestamp, generating a durable
`run_group_summary_asks` row. The summary pass rechecks the committed state in its own
transaction. If the group has work held by Pause and no claimed job is still going,
`run_ends.release_paused` releases the held results. A job that commits while
the summary pass still sees it as running leaves another summary ask. This covers the
case where the worker read the group just before Pause committed.

`mark_family_boards(held_only=True)` marks `data` only for boards and model setups
that carry a score mark and asks their rebuilds, plus a benchmark whose stored rounds
lack a finished trial. A public listing holds its parts in
its refresh and keeps no score mark. The summary pass also asks the listed benchmark
to refresh. A listing can merge multiple asks into one refresh through its existing
workflow. A resume asks nothing and makes the run going again: its
next score is held, and its end, or the next pause once nothing it launched is still
going, builds it. A cancel of a paused run
takes its locks in the same order and asks as any cancel does. The
rerun refusal, cancellation's `unsettled_group_ids` and `measure_comparison` still
count queued work on a paused run as unsettled, since a resume could run it. On
every lane alike (the pause belongs to the run group, whichever lane runs its jobs), a
paused run's scores so far now enter the board's statistics and the public listing's
`analysis` and `measures` parts at the pause, or at the end of the last job it launched;
until 2026-11-17 a paused run held them until it ended.

From 2026-11-12 to 2026-11-13 a score mark took a light build instead (`_light_document`,
`store_light`, `store_inputs(whole=False)`), which recalculated the touched run group's
rows from stored cells and left the comparing sections for the run's end. On the
2026-11-10 production copy it took a median 1.6 s against 9 to 11 s for a whole pass, most
of it the page and the selection, which a held pass still computes. It is removed.

A run's last job marks `data` on every board holding a family of that run
(`run_ends.runs_ended`, `run_families`), so the comparing sections are built once
per finished run; a run that ends on a retry decision marks in `ask_after_retry_decisions`,
and so does a cancel that ends a run whose last open job awaited that decision.
A job in no run has no such end and marks `data`, as a removal and a task's own change do.
Until 2026-11-12 a second workflow (`AnalyzeBoardFollowWorkflow`) recalculated the stored
inputs beside a whole rebuild per job; both took the group's advisory lock, and production
spent 24% of its statement time waiting on it (Query Insights, six hours, 2026-11-12). It
is removed with the coverage columns only it read (`sampled_tasks`, `sampled_versions`,
`sampled_runs`).

## Marks and the rebuild

A mark is a reserved part, `["stale"]`, of the board's own `analyze_board_parts` rows. Its
digest is the time it was set and its value says why: `score` (a job of a run still going),
`data` (a run's end, a removal or a member change) or `definition` (the group's own
definition changed). What a `score` gathered sits beside the value, in the row's `changes`
column, which Zero does not publish (`services/zero/publication.json`): each change names a
task and the evaluation-config digests of every trial the job's projection rewrote, and the
same list goes to every board holding that task, so in the published value a board's readers
could read the digest of a run they may not see (they sat there from 2026-11-12's light
build until the release carrying migration `3b8f6d2a9e71`; the migration only adds the
column, and a mark standing at that moment keeps its value, which the release running
until the deploy still reads, until its next mark or clear moves it). A mark is never weakened: a `score` mark
set over a `data` or `definition` one leaves its reason and its digest as they are and adds
its changes to the column. The whole build that mark asks for can then still clear it,
and when it does, `clear_mark` leaves the gathered changes as a `score` mark with a new
digest, so the next pass holds the board as for any score in a run still going. Before this (2026-11-12), a job scored
while a whole build ran moved the digest, the build could not clear the mark, and it stayed
`data`: in a four-minute production trace two of three busy boards never left whole builds.
A `data` or `definition` mark set during a build still moves the digest and asks for another
whole build. `clear_mark` deletes first, and only a mark with no gathered changes (or a
`score` mark), then turns what is left into the `score` mark: a score that commits between
the two statements fails the delete's test and the update takes it. A model setup's pass
stores only dirty setups (`rebuild_model_group_settings` in `leaderboard_model_refresh.py`).
Its builds read and compute `model_group_page`, `_document` and `_trial_tasks` outside a
transaction (each read its own statement, `reading`) and without holding the setup's
advisory lock, then one short transaction takes `lock_setup` (`analyze-setup:<id>`, via
`lock_and_verify_setup`) only to store and never hold the setup's row. Under `lock_setup`,
the store function that `build_model_setup` returns checks that `setup_definition_digest` and the pre-compute snapshot
(`read_setup_build_snapshot`: the setup and board `computed_at` stamps and stored page md5
digest, queried as scalar columns so `settings.updated_at` in `session.identity_map` is
never overwritten) still match; if a save changed the
definition or an overlapping build already stored a newer result while the build computed,
it writes neither the stale page nor the board, leaves the board marks and `dirty` in
place, and sets `RebuildPass.again` when the setup remains dirty. `model_group_page` materializes the setup's selected-family
evidence once (`model_group_evidence`) and classifies all saved groups in a single join
against one bound `jsonb_to_recordset` relation (`model_group_definitions`,
`_group_definition_rows`), deriving each group's merged original configurations directly
from `score_samples`'s kept rows without a second `SELECT DISTINCT` over
`model_group_samples`. A save takes no setup lock (2026-11-16): it takes its owner's
save lock and the row (`routers/leaderboard_model_groups.py`), writes the definition, marks
the setup and returns, so it never waits out a build's store (`build_model_setup`). Its
board marks can wait on a build only between that build's `clear_mark` and its commit, a few
statements later. The save holds the setup row meanwhile, so a commit that marks it
waits that same window. A build reads the setup and its groups in one statement
(`model_group_context`, `populate_existing`) and builds both its page and its board's
failure windows (`build_model_setup`'s `windows`) from that read. It stamps that
statement's `updated_at`, so a save during a build leaves the setup dirty for the next pass
and never mixes into the board it stores (2026-11-16). Until 2026-11-17 every scoring
commit marked that row (a going run's score now leaves it alone, `mark_setups`), and while
a build held it `FOR UPDATE` those commits waited for the build to end
(production, 2026-11-12, 5:15 to 6:15 PM ET: 363 marks at a mean of 1,154 ms, 419 s of lock
wait). The build stores the page and board without writing the row; after it commits,
`_stamp_built` sets `computed_at` in its own one-statement transaction and clears `dirty`
only when no mark is left on the setup's boards and the row's `updated_at` is the one the
build read, so a run's end or a save landing meanwhile is taken by the pass after. A stamp that
fails is logged as a failed build and leaves the setup dirty. It is excluded from the split and assembled document, from
the store's delete of vanished parts and from `read_documents`, and a delete trigger removes
it with its board. Zero already publishes the table, so the open page sees the mark appear
and clear.

A job end that ends its run, a removal or a task change asks for its owner's rebuild after
the commit (`drain`, `request_rebuilds`), so a board moves with nobody viewing it; a job of
a run still going marks its boards held and asks nothing (2026-11-17), and one with no
trial marks nothing. Pending asks, run-end flags and per-owner cause labels are held in frames
keyed by the innermost `SessionTransaction` (`RebuildAskFrame`, starting the session's root
transaction before the first statement when none is active): a released savepoint unions its
frame into its parent (`commit_rebuild_frame`), a rolled-back or closed savepoint or session
discards that transaction's uncommitted frame (`discard_rebuild_frame` on `after_transaction_end`),
the `before_commit` listing hook reads the surviving root frame (`root_rebuild_frame`), and only
the outermost commit pops and starts each surviving owner once (2026-11-19). Only a write asks (2026-11-16): a REST read (`/analyze`, `/analyze/status`, the
model-groups page, the stored leaderboard page and its groups summary) answers at once
with what is stored and starts nothing, and a Zero query reads stored rows alone.
An owed mark, and for a model setup its `LeaderboardModelSettings.dirty`, is the durable
demand: each is written in the change's own commit, and only the start after it can be
lost. A held mark owes nothing itself: its run's end writes an owed data mark. A
start that fails is logged and arms the process's one retry of its start pass
(`retry_beside`, key `START_PASS`): after 1 s, then after twice the last wait with no
ceiling, the process reads `marked_owners(owed=True)` again and starts each owner, until a
pass whose read and starts all succeed with no failure reported while it ran. A start pass
whose read or a start fails arms the same retry. A failure while the retry waits or runs
only asks it again, so an outage leaves one task however many owners fail, and the process
keeps nothing per owner: the marks are the record. A retried start carries no
`run_finished`, so an owner whose run's last job lost its start waits out at most one 30 s
gap. Starting an owner twice is harmless: `USE_EXISTING` joins the running workflow, whose
`ask` is one flag. Until 2026-11-16 each failed start had a retry of its own per owner.
A start lost with its process is made by the next process's start pass:
the API, the job worker, the score worker and the dataset orchestrator each run
`ask_owed_rebuilds` once beside their start, after the start-up score projection where one
runs, which starts every owner that still owes a pass (`marked_owners(owed=True)`): one
holding an owed board mark, or one with a dirty `LeaderboardModelSettings` row and no mark (a
setup a build has not yet cleared). At shutdown each of those processes cancels its start
pass, its retry and every start still running, then disposes its engine (`stop_beside`);
the marks keep that work for the next process's start pass. The CLI, a short process, runs
no start pass and starts no workflow: at the command's end it runs each pass its commits
asked for, a benchmark's, a dataset's or a listing's, the listings last, so a listing reads
the boards those passes stored (`_run_asked_passes`). A step that failed there is logged as a warning and its marks
wait for the next write or process start. Until 2026-11-16 the CLI dropped a dataset's ask,
which the 5-minute pass below then recovered. From
2026-11-14 to 2026-11-16 the worker's housekeeping loop ran that pass every 5 minutes
(`analyze-rebuild-ask`), and every read above asked as well. The start is `AnalyzeBoardRebuildWorkflow` on the control queue, id
`analyze-rebuild-{kind}-{owner}` with `USE_EXISTING` and an `ask` signal, so any number of asks
share one run. The first ask runs at once. After each clean pass the run stays open for `REBUILD_GAP`
(30 s), so asks arriving together (runs' ends, a removal) share the next pass, and an owed
mark or an ask that arrived by then runs it. Each ask is one history event and adds no pass, so the run continues as new
when Temporal suggests it or once its history passes 1,000 events (checked before each pass), and the next run opens with the pass an ask pending then owes. A job whose commit leaves its run with nothing going says so (`runs_ended`),
and that ask ends the gap at once; a job in no run never skips it. The read takes the
per-run advisory lock (`watched-run:<run>`, a key kept from the removed watched groups so
processes on both sides of a deploy share it), held to the
end of the job's commit: a job's own commit projects it, so without the lock two last
jobs committing together each read the other as running, both would mark `score`, and
the run's comparing sections would never be built. The drain reads a run's end once. Passes for one owner never overlap: 207 production passes on RandomBench took a median
36 s and at most 272 s (2026-11-06), so a run ending just after a pass starts reaches its page
in about 100 s there, and a median owner's in under 60 s.

The pass heartbeats, so a worker killed mid-pass frees the owner's run on its
heartbeat timeout instead of holding every later ask for the 30-minute limit. A start that
fails is logged and never fails its write's commit; the mark stays, and the process tries
the start again (above). The permission pass writes nothing to Postgres, takes no writer
lock and starts no workflow.

A pass that fails waits and runs again (2026-11-16). A pass in which a board or a model
setup failed keeps those marks and reports it with a non-retryable
`AnalyzeRebuildStepFailed`, raised once the rest of the pass is done, and a pass that runs out of
its three attempts fails the same way. The run then waits 30 s (`FIRST_FAILURE_WAIT`) before the
next pass, twice as long after each failed pass in a row with no ceiling (past the longest
timer Temporal holds, a protobuf Duration, which 35 failures in a row pass, it waits for
an ask alone); a clean pass
resets the wait, an ask ends it at once, and the count rides through continue-as-new
(`failed_passes`, behind the `analyze-rebuild-failed-pass-wait` patch). The wait is
`wait_after_failure` in `workflows/retry.py`, which the score drain shares since PR 04a.
Each failed pass
logs the step's own warning and Temporal's `Completing activity as failed` at WARNING,
which no alert policy matches. A run open across that deploy read the patch as absent at
its start, so it adopts the wait at its first live failed pass instead (a patch id per
pass, `analyze-rebuild-failed-pass-wait/<n>`); an older history whose pass failed still
replays the failure it took.
A public listing's refresh is its own owner, of kind `listing` and keyed by the listed
benchmark, so it runs in its own workflow (`analyze-rebuild-listing-{benchmark}`) and no
board's pass delays it (2026-11-17, issue #2008: the refresh ran in a pass's `finally`, which a
pass cancelled at its 30-minute limit never reached). Its pass is `refresh_listed`, in one
transaction. A failed refresh fails that pass, which waits and runs again as above. Four
kinds of event ask for it:

- a commit that asks a listed benchmark's pass: a `before_commit` listener
  (`ask_listings_on_commit`) reads which of the commit's benchmarks are listed and asks
  their refreshes, with the run's end passed on. It is registered after the listeners that
  ask passes in the same commit, `_project_scores` and `_ask_for_settled_runs` (a cancel or
  a pause that ends a run), so it reads their asks too;
- the start of each benchmark pass (`ask_pass_listing`, from the worker's activity), so a
  pass no commit asked, such as one the start pass starts, a rerun or an activity retry,
  still refreshes the page as each pass did before. That refresh reads the boards as they
  stood when the pass began; the listed setup's stamp below carries what the pass built;
- the stamp that stores the listed setup's board (`_stamp_built`, `ask_setup_listing`). A
  benchmark's pass builds its model setups first, so a group step that hangs never delays
  the page's leaderboard. A stamp that leaves no mark skips the listing's 30 s gap, as a
  run's last job does, so the refresh follows the stored board at once; a stamp that
  leaves a mark asks with the gap, since another build follows;
- a change only the listing shows, such as a rename, labels or a publication. These ask for
  the listing alone and run no board's pass (`refresh_listings`, `set_listed`). A pause that
  leaves nothing launched still going asks the same way, so the refresh builds the parts its run held ("A pause ends a run for its
  boards").

The start pass also starts each listing whose setup's stamp (`LeaderboardModelSettings.computed_at`)
is after its `refreshed_at` (`behind_listings`), so a lost start is recovered as a lost rebuild
start is ("The public site's listing" in `okf/datasets/custom-benchmarks.md`). A refresh sets
`refreshed_at` to its transaction's start on the database's clock. The board's own
`computed_at` is its build transaction's start, so a refresh that read the old board while
the build ran could be later than it; the stamp is written only after the build commits.

A pass over a board that did not change writes no row: `_store_board` compares the row (the
pass loads its deferred page columns for this) and `store_parts` compares each part's digest,
`store_inputs` leaves a configuration whose facts did not move, and `computed_at` moves only when
one of them changed. So "Calculated" on a page says when its numbers last changed, not when they
were last checked. The mark and its clearing still flip `scores_updating`, by trigger.

Rules this sets for users: opening Analyze or a leaderboard after a change shows the last
stored board labelled updating until the rebuild lands (custom benchmark and dataset
lanes alike). A board marked `definition` is not served as a stored leaderboard page (the
page would show the old selection), so the leaderboard reads the live computation
(`serves_stored_page`), while Analyze keeps showing the old board labelled updating. A
group with no document yet, or a partition its rebuild has not stored, shows as building
where it answered 404. A replica-served leaderboard shows updating while its board is marked and redraws when the
rebuild lands.

One lock order holds for every transaction that marks a board (`lock_order.py`): the
task rows it writes, canonical member rows, task keys, custom member rows, score
families, run-end turns, board owners, board marks, campaigns, then issues. Since
2026-12-05 (STA-413) a writer whose statement fires a member trigger takes the first
four stages through one entry point, `lock_task_writes` (`lock_benchmark_writes` for a
membership write, both in `canonical_task_counts.py`), in each transaction before that
write: its commit drains canonical member rows, which a trigger that locked keys or
custom rows first would ask for out of order. The entry point also covers the families
a later refresh in the transaction locks, the families of runs queued on its families
or settled by the transaction (which the commit's drain locked until STA-1533), and the
keys of forks returned to a task it writes (which that task's trigger rewrites). Any
family it holds may be refreshed later, and that refresh expands one more hop over fork
returns and queues that hop's custom-only families (`_defer_custom_only`) for the
drain, which expands each by a hop again. Since 2026-12-23 (STA-1533) a score commit's
own lock (`_drain` and `skip_unscored`, `follow_runs=False`) takes the families it has
queue rows for and their fork returns, and no other family of their runs, and a drain
recounts only the family it projects. A job counts on its own task alone, and every
change to a job queues that task, so a run's end moves no count of its other tasks.
Before, each commit of a run locked every task of that run first, so a run's launches
and ends waited for each other there. They can still meet later: run ends at their
run's turn and the board owners, and any two on a published benchmark at its
publication row, which each locks to recount it and holds until it commits. A drain of
several families locks all their publications in one id-ordered statement
(`lock_publications`), after the owner locks and before its first recount: locked family
by family, two commits could each hold a publication the other needed. The
version delete below recounts more families after its drain, so it names them first
(`recounts`) and that statement takes theirs too.
One count does depend on another task: a run holding an unapproved generated task is
hidden whole (`unapproved_group`). No application code approves one, but deleting the
version (`remove_version`, a draft delete too) unhides its runs, except a run another
unapproved version still hides. That delete recounts the unhidden runs' other tasks
itself, after its marks and before any campaign, and `lock_versions` locks their member
rows with the version's own. Until STA-1533 it did not, so the people such a run is
shared with saw no count for those tasks until the run ended, or until each task
changed again if it had ended already. The entry point still follows runs, a superset
of what its commit locks. Since 2026-12-06 (STA-485)
the entry point repeats the queue scan, the run expansion and the hop until a pass adds
no family, so a run queued on a family only a run or a hop added is held too. A job that
pass finds runs only on families already held, so new jobs queued on held families do
not keep it scanning; each further pass adds a family, and the families its reads return
are finite. Its task stage
(`lock_task_rows`, one id-ordered pass) also takes the task rows a write's foreign keys
check (`referenced`: a fork return's fork and parent, the tasks a membership write adds)
in that check's own `FOR KEY SHARE` mode, since the check waits on a deletion,
visibility change or review move holding the row `FOR UPDATE` before member rows; a
referenced row a later call writes is locked again. Rows a write updates count as
written: a publication or ingest batch locks every version of the identities it indexes
(`identity_versions`), since a new version supersedes the newest and a re-index
refreshes its own. A removal (`task_deletion.lock_versions`) takes, in that same pass,
the rows it deletes (`deleted`, `FOR UPDATE`), the predecessors it rewires (written) and
the surviving successors it points them at (referenced); before STA-485 it took the
deleted rows in a statement of their own ahead of lower-id predecessors and never took
the successor. A family outside its set
raises `LockOrderError` rather than waiting. A concurrent change to member rows
or fork returns can still cause that error. The first member lock records the jobs
it expanded, including the final pass, with its transaction and savepoint. Later
queue scans follow only those jobs. If another writer queues a new job for a held
family, `project_pending` leaves that row queued and requests a fresh drain after
commit when a starter is available. This keeps a shared run from adding unrelated
fork parents halfway through a publish. Without a starter, the writer processes
the row inline. Its own inline rows, explicit jobs and settled asks still pass
through the lock-order check. `reach_all` records a stage's keys in one pass over the held records; a
record made before the session's transaction begins binds to the one its lock statement
begins next.
Task identity and org advisory locks come before all of these: a dataset publication
takes its member rows after `org_refusals` locks its orgs, as an ingest batch does.
Before indexing, the publisher follows each incoming digest through its fork
descendants and reads their trial jobs. Inserting canonical memberships queues
those jobs in the publish transaction itself. Even when the queue starts empty,
ingest needs the member rows for every family in their runs and its fork returns.
`test_member_lock_writers.py` fails when a service function writes a trigger source
table without an awaited entry-point call on every path before that write in that
transaction: a
call inside a branch covers only later writes in that branch, or in a later branch on
the same parameter the function never rebinds (`if apply:`). It reads a row a service
fetched with `session.get` from such a table, then deletes, as a write. For deletes it
also resolves annotated parameters and local helper returns, scalar selects, and model
tuple or scalar-select loops against the ORM's mapped classes; an unknown type falls
back to the existing receiver names.
The unknown loop or collection bindings on main are `task_deletion.py:540`,
`campaign_follow_asks.py:147,215`, `leaderboard_model_groups.py:569`,
`human_review_requests.py:703` and `leaderboard_groups.py:825`.
A `return` or
`raise` after a commit ends that path, and `x if apply else y` counts as a branch on
`apply`. A lock in a `try` body covers writes after the `try` only when every handler
raises, returns or takes the lock again, and one in a `session.begin()` block covers
nothing after the block, which commits. An awaited `rollback()` ends cover like a
commit, and a commit in a loop ends, for the writes in that loop, the cover taken before
it, unless its body then leaves that loop (a `break` leaves only the innermost loop
around it, a `return` or `raise` every loop). A raw SQL `SET` names its columns in any case. A writer whose callers lock for it is
listed with them in `DELEGATED`, and the test fails when a call to it comes from an
unlisted caller, including one importing it under an alias, or one that does not take
its named lock on every path first. `reach` records each stage a session's transaction begins and
raises `LockOrderError` for an earlier stage asked after a later one, since no retry
makes the locks already held safe; the savepoints that swallow errors re-raise it. A
released savepoint's locks stay held to the outer commit, so `reach` keeps their records,
and a rollback to a savepoint drops them (`after_soft_rollback`), since the locks go with
it. A repoint (`repoint_members`) and a score (`mark_family_boards`) both take every owner's
advisory lock before their first mark, in sorted order, so two owners marked in opposite
orders by a fork save and a score cannot deadlock. A score takes those locks in one sorted
statement inside a savepoint and reads the owners again (`lock_family_owners`). An owner
the re-read finds new rolls the savepoint back, which frees the locks, and the next
attempt locks every owner found, sorted, so nothing waits for a lower owner while it
holds a higher one. An owner committed after the last read, while the projection runs,
can still ask for a new owner after the marks began and raise `LockOrderError`. A path
that plans owners (`PLAN_OWNERS`, a task removal's) has them locked even when no board
holds its families. The judge pairing's store inserts a row that references the benchmark,
so its lock step key-shares the benchmark's row first and then takes the owner's lock
(`_lock_judge_store`, 2026-11-26). An editor that holds the row FOR UPDATE while it waits
for the owner lock, as every member write does, can no longer deadlock with a step that
holds the lock and waits for the row's foreign-key check. A group step's lock does the
same before its group's lock (`_lock_group` through `_share_benchmark`, 2026-11-26).
Before that, a step held its group's placeholder row and waited on the benchmark row for
its next partition's insert, while a group save, settings save or member edit held the
benchmark row FOR UPDATE and its renumbering waited on the placeholder, which deadlocked.
A group step that saw its boards' marks stops at `_moved` when the benchmark is deleted
after the read, since the deletion cascades those boards and their marks away. The judge
store's key share does not stop a store for a benchmark deleted after the pass read its
boards. It finds no row and goes on. `_rebuild_step` stops it after the lock, by one of
two checks. The deletion cascades to the judge row, and the trigger that drops a deleted
board's parts takes its mark with it. If the step saw that mark, `_moved` returns: the
pass stores nothing and does not ask again. If it saw none, `computed.fresh` runs. The
deleted benchmark's boards and saved groups cascade away, so `fresh` reads no boards,
which differs from what the pairing read, and the pass stores nothing and asks again. A
pass that read no boards has nothing to pair: `_judge_pairing` returns `None` and
`_store_judge` inserts no judge row, so a deleted benchmark gets no insert from it.
A group saved after the pass read its marks has a mark the pass never saw, so `_moved`
cannot read its clearing as a change, and the stored rounds write takes no mark at all. Both stores call `_share_benchmark` first
and store nothing when the benchmark row is gone (2026-11-26). Before that, their insert
failed the benchmark's foreign key, and the pass failed a step and waited out a backoff.
A repoint, a task-version delete
(`remove_version`), the benchmark builder's `_finish` (before `set_member_order`) and the
retry scheduler (before its ask) also project the transaction's queued score rows before
their first mark, so those marks land there and not at commit. Every member mark
(`_mark_member_boards`: a create, an append of owned tasks or forks, a reorder, a
replace) does the same with its benchmark as a planned owner (2026-11-24), so a
transaction that queued scores before its member write never asks a family after it. Like
the repoint, it defers the projection's campaign and comparison steps (`defer=True`) and
runs them after its marks, with a reorder's dropped families in the same campaign step.
Deleting a draft removes
every version first and then projects and marks once (`mark_removed`), since a second
version's removal would queue a family after the first one's marks began. A drain only try-locks a
family while it skips the unscored ones and blocks on the families it projects after that.
It takes those locks under `_isolated`, so its transient retry (`TRANSIENT_ATTEMPTS`)
applies. A lock that still fails leaves the rows queued and stamped, and the caller's
write commits. Once it holds the locks it reads the queue rows it selected again by
`queue_id` (`_still_queued`) and drops those another drain projected and dequeued while
it waited, so two drains over one family project it once. A selected row the other drain
never read is still there and projects, and a row queued after this drain's own
selection stays queued for the next drain. Every row a drain fails (the family lock, one
family's projection, or the skipped families' marks) is left by its own commit
(`FAILED_KEY`, set in `_fail`), since it cannot lock or mark a family after the marks
or a campaign follow began, and the next change to the family projects them.
The drain inserts a placeholder row for a saved group that has none (`_held_boards`), under
the owner lock, and that insert key-shares the benchmark row. A member edit holds that row
`FOR UPDATE` and then asks for the owner lock, so a drain that inserts would wait on an edit
that waits on the drain. A rebuild therefore never deletes a still-saved group's row. It
empties the row in place (`_blank_board`) and a later build reuses it, so the drain finds a
row and inserts none. Migration `20261126_heal_holed_group_boards` gave every saved benchmark
group that still had no row the row `_held_boards` writes, unmarked, so the drain inserts none. A
reader sees no change, because a blank row with no mark reads as no row. A dataset group's rebuild still deletes its row, because no dataset
editor holds the publication `FOR UPDATE` while it waits on the dataset lock (`_lock_dataset`).
A campaign row key share (a join, a start, the reconcile pass) counts as the campaigns
stage, so a join projects the scores its launch queued before it takes the share
(`_claim_launch_bind`), the reconcile pass projects its queue before `hold_campaigns`,
and an end locks its rows `FOR UPDATE` last, after the same projection. A repoint, and every member mark that can add since 2026-11-25 (`_mark_member_boards`, whose `follow_queued_jobs` appends added members with `follow_added_members` under that lock and before its recount; a reorder or drop passes none), locks its pinned campaigns `FOR UPDATE` at once
(`follow_queued_jobs`, `ending`), since a weaker lock upgraded later deadlocks with a sweep's key share. A repoint runs its comparison step, the only one that locks an issue, after
its campaign locks.
Only `testing.py` and tests clear the record (`forget_for_harness`), where a test stands in
for a request's commit. In `testing.py` these are the API harness's request session and
`testing.drain_queued`; the score drain of the same name in `score_projection` clears
nothing. In tests it is each fixture or helper that stands in for a commit, such as the
publish scope `session_scope_for`, the public-analysis `_pass` and the builder-tool `_turn`.
The catalog test's seed (`test_leaderboard_model_catalog.py`, deleted in STA-107) committed its
queued scores before it saved a setup, as production's separate requests do. `worker_sessions` share the
test's transaction id. The run-list `_answer_asks` (`run_withheld_test_support.py`, deleted in STA-107) therefore
re-stamps the test's queued rows with `xact_id` 0 before its worker pass, so a worker
commit's `project_pending` (one select matching `txid_current_if_assigned()`, empty when no
id is assigned) leaves them to the drain. Production's worker runs in its own
transaction and never sees them as its own. The two-public-family drain test in
`test_score_drain.py` (deleted in STA-107) committed the writer and drained through independent worker
sessions. A savepoint fixture shares the writer's transaction id, so after marking the first
family its commit hook can try to lock the second family and raise `LockOrderError`.

## The pass's timing line

Every pass logs one line, raised or not, from `timed_pass` in `pass_timing.py`: in the
worker activity (`analyze_rebuild_pass`), in `rebuild_all_marked` (tests and recovery) and
in the CLI's asked passes (`_run_asked_passes`). It is an `info_line`, so it reaches
the log under the API's WARNING root. It records time and counts and changes nothing a pass
does or writes. The score startup pass has separate completion-only timing; see
[Startup score projection timing](zero-display-sync.md) for its line (STA-462).

The line opens `analyze rebuild kind=` and `owner=` (the kind and the owner's id), then the
counts `again`, `groups`, `partitions`, `held`, `setups`, `mark_score`, `mark_data`,
`mark_definition`, `listing_hold_analysis`, `listing_hold_measures`, `reader_query_count`,
`reader_query_rows`, `reader_whole`, `reader_families` and `reader_committed`, then `groups_ms`,
`recount_ms` (the exclusion counts of the unmarked groups, STA-1532), `judge_ms`,
`setups_ms`, `listing_ms`, `rounds_ms`, `totals_ms` (a dataset pass's creator totals step,
0 on a benchmark pass), `readers_ms` (a benchmark pass's reader debt step, STA-878c, 0 on a
dataset pass), `reader_pages_ms` (a benchmark pass's Model and Standard reader steps, 0 on a dataset
pass), `other_ms` and `total_ms`, then `lock_ms`,
`leaderboard_ms`, `selection_ms`, `descriptive_ms`, `statistics_ms`, `sectors_ms`,
`clean_ms`, `page_ms`, `parts_ms`, `inputs_ms`, `keys_ms`, `setup_wait_ms`, `reader_lock_ms`,
`reader_query_ms`, `reader_writes_ms` and `reader_query_max_ms`, each as `name=value`.

The mark counts come from the initial snapshots of Standard, Model, judge and dataset
rounds header boards.
The listing counts record whether the pass chose to hold Analysis and Measures.
`analyze rebuild ask` logs `kind`, `owner`, distinct `reasons` and `gap_bypass` at
outer commit. `run_settlement` covers both cancellation and a retry decision that ends
a run through the settlement listener. `listing_publication` records visibility changes
that can add or remove runs from listings. `analyze held score` counts committed
arrivals on the held-score path once per affected owner and family.
`analyze rebuild recovery` logs the attempts the start pass makes from its usual scan.
For the 24-hour recount, aggregate by owner kind, owner ID and UTC hour. A worker may
coalesce asks or repeat a pass, so the counts support comparison at the hourly grain.

The reader fields count totals queries and their returned rows, whether the debt step chose a
whole rewrite, and the families it chose for a narrowed rewrite. `reader_committed` is 1 when
the debt transaction and session exited successfully; 0 also covers a step not run or a
failure after commit. `reader_lock_ms`
times the owner lock; `reader_query_ms` sums totals SELECTs and mapping fetches, with
`reader_query_max_ms` the longest one. `reader_writes_ms` sums reader totals, manifest and
debt writes. These steps sit inside `readers_ms` when the debt step runs; the remainder is
unclassified. A failed or cancelled pass can log partial timings, and query time includes
database, network and result transfer. The totals writer can also run in another timed pass.

The **phases** (`REBUILD_PHASES`) divide the pass into non-overlapping times. A benchmark
pass builds setups, groups and judge pairings, stores rounds, settles reader debt and then
builds Model and Standard reader pages. A dataset pass starts with creator totals and the
rounds header (STA-254), then handles groups, judge pairings and setups. The listing refresh
has its own pass. `other_ms` accounts for time outside those phases. The logger rounds each
field to milliseconds, then sums the eight phase fields and `other_ms` to get `total_ms`.
This can differ from the elapsed time by a few milliseconds.

The **steps** (`REBUILD_STEPS`) measure kinds of work across phases. For example, both owner
and reader Standard pages contribute to `leaderboard_ms` and `page_ms`. The judge step
uses `_store_board`, so it contributes to `parts_ms` and `inputs_ms` too.

- `lock_ms`: the group's locks. A benchmark's group step key-shares the benchmark's row
  and then takes its advisory lock, so a wait behind an editor holding that row FOR UPDATE
  counts here; a dataset's group step takes only its advisory lock, and the dataset judge
  step's lock is not counted.
- `leaderboard_ms`: the read of the group's whole leaderboard (`benchmark_leaderboard`,
  `score_saved_group`, `model_group_page`).
- `selection_ms`: choosing the trials (`_selection` and `_add_attempts` in `_document`,
  not the in-memory work after them).
- `descriptive_ms`, `statistics_ms`, `sectors_ms`, `clean_ms`: the descriptive SQL and the
  reads after it, the statistics and sectors threads (timed from outside, so the hand-off
  counts), and the recursive clean of the document. From 2026-11-17 the clean skipped the `Plain`
  task correlation list; both went with the task correlation card on 2026-11-30 (STA-110).
- `page_ms`, `parts_ms`, `inputs_ms`, `keys_ms`: `_keep_page`, `store_parts`, `store_inputs`,
  `store_board_keys` (the board's stored keys, Delivery through Zero).
- `setup_wait_ms`: the wait for `lock_setup`.

`groups` counts group steps run, `partitions` counts documents built and `held` counts boards
that returned early because a run was still going. `again` is 1 when the pass asks for another,
including when Standard finds a newer fresh stamp before writing. `setups` counts setups
whose build started. A setup that fails still counts, as
a failed group step does in `groups`, so `setups_ms` divided by `setups` is the time per
attempt (`test_a_setup_whose_build_fails_still_counts_with_the_time_it_took`, deleted in STA-107).

The tally is a `ContextVar` set for the length of a pass. No signature carries it, a lap
outside a pass does nothing, and passes open at once in one loop keep their own tallies
(`test_passes_open_at_once_in_one_loop_keep_their_own_laps_and_counts`). The labels are the
`Literal` types `Count`, `Phase` and `Step`, and `REBUILD_COUNTS`, `REBUILD_PHASES` and
`REBUILD_STEPS` are read from them. The tally's counter is keyed by `Counted`, the union of
`Count` and the housekeeping rows' count labels, so mypy rejects a call site, or a direct
`tally.counts[...]` assignment, that misspells a label instead of letting its time drop out
of the line. Since 2026-11-17 `timed_row` opens the same kind of tally, in the same `PASS`
variable, for each run of three housekeeping rows, and `temporal-orchestration.md` lists
their labels and line. `lap` in `pass_timing.py` is the one
implementation of a lap, and the score drain's `_lap` (`score_projection.py`) calls it with
its own clock. A step that raises is still lapped, and a failed group or setup step is still
swallowed and logged as before, so the pass's line shows the time the failed step spent.
`scripts/time_board_rebuild.py` times a build of a 10 by 330 benchmark on a temporary local
database and prints each case's line fields. Each sample calls `rebuild_owner` once.
It seeds with `seed_board_evidence`, which
runs `ANALYZE` on its `EVIDENCE_TABLES`, the five tables the projection reads, before it
drains the score queue (2026-11-19), so they carry planner statistics when its timed
passes run. It refuses any database URL that is not a local
`ge_test*` one that names an async driver (`postgresql+asyncpg` or `postgresql+psycopg`, the
two `create_async_engine` can open). `local_dsn` makes that check through
`is_local_test_database` in `scripts/local_test_database.py`, and
`cli/tests/test_local_test_database.py` and `cli/tests/test_time_board_rebuild.py` hold it.
`scripts/time_group_statistics.py` times `group_statistics` and its parts, best and median of five,
on the seeded fixtures of `services/api/tests/analyze_statistics_support.py`. With `--dump DIR` it
writes each output as JSON with repr floats, and `--module PATH` loads another revision's
`analyze_statistics.py`, so two revisions compare byte for byte. `test_analyze_statistics_parity.py`
holds eleven fixtures to digests recorded before the 2026-11-17 rewrites (floats to nine digits).
STA-110 (2026-11-30) re-recorded them without the removed fields. The three-attempt fixture's rewards
changed too, since the removed extra measures had drawn from its random stream; run on the old
fixtures, both builds wrote the same value for every kept key. STA-1231 (2026-12-22) re-recorded only
the `pairs` digests and each ability's `se`. The Rasch fit's `irt_ability` and `irt_difficulty` are compared by a
relative tolerance instead, since L-BFGS-B stops at its default tolerance and lands on different
digits per platform (a Linux run moved `irt_difficulty` on one fixture). `IRT_RTOL` is 1e-9, about
60 times the largest Mac-to-Linux gap measured on 2026-11-17 (1.6e-11), and `gap` prints the
largest difference on the machine that runs it. `cli/tests/test_time_group_statistics.py` holds the
script.

## Stored public benchmark status

[ADR-0061](../adrs/adr-0061-public-analyze-boards.md) adds a worker-written
answer for a published custom benchmark. `public_answers` runs the same setup or
group check as the status API, then excludes covered tasks requiring aliases.
A Standard partition must pass for a contributor with no personal rights. Its judge is
granted with it when the two pass together, and left out (null judge ids) when only the
partition passes (STA-1296). `_versions` therefore lists each group board as current both with
its stored judge and without one. A Model setup has no judge. The worker stores their ids,
calculation times, the default selection and the ten status fields together.
Only assessments the stand-in may read enter the counts.

An unpublish, archive, deletion start, loss of access or document change
withdraws the affected grant at commit. Since revision `5b0e71c4da92` the rows
of a public regrade or run-group re-run leave the grant in place, and a change only a rebuild made swaps it for a
`waiting=true` row in that commit; every other change deletes the waiting row too
([ADR-0061](../adrs/adr-0061-public-analyze-boards.md) lists each). When a live public
board gets no grant,
the worker stores a separate `public_analyze_states` row with no relation to
parts (`waiting=true` when an unbuilt partition falls back to another marked
partition and the board still holds a grant or a waiting row, `waiting=false` when it
holds neither, as after a loss of access, on `AnalyzeStatsUnavailable`, a non-pending mismatch
or a hidden-task alias) and deletes it when a grant is written or the board
stops being live. Since revision `1e2ab0933b2e` pass five deletes a denied row in the
commit that asks again, so a repeated identical denial is a new row; the
revision also asked once for every board then stored as denied.

Since STA-1034-P2 both REST reads of a custom benchmark answer a live public selection
from its stored answer (ADR-0061, Delivery). The rule, in `analyze_stats.py`:

- The selection's shared row is the one under `audience:signed_in` for its model
  setup, its group's named partition, or else the row with `is_default` set, while the
  benchmark is public, not archived and not being deleted (`_public_row`;
  `public_benchmark` in `task_access.py`).
- With that grant, the status read returns its stored status with the reader's
  `replicated` flag (`read_group_status`, `_replication`), and the board read returns
  the stored status spliced with both boards' part texts from one statement
  (`read_group_stats` through `_public_document`). Neither reads coverage, grades or
  report visibility.
- With no grant, a status read that sends `include_pending=true` (the custom status
  route only, in `custom_benchmarks.py`) returns `{"kind": "pending"}` while the board
  is owed an answer: the selection has a waiting state, or the model setup's or named
  partition's board has an ask. One statement reads the grant, the waiting state and
  that ask (`_public_status`).
- A default selection with neither a grant nor a state row has no public row naming
  its board, so a pending read takes the partition `benchmark_partition` picks, as the
  drain does for a grant's `is_default` (`_is_default_group` in `board_keys.py`), and
  reads that board's ask (`_public_status`). It picks among the group's built rows, or
  its marked rows when none is built, the one whose stored document names its group
  the default, else the first by partition (`benchmark_partition`, `_partition_rows`).
  When it finds no row the read is not pending. A drain committing between the two
  statements has removed the ask, so the checked status answers.
- Otherwise both reads keep the per-viewer rule. A status read without the flag still
  gets a grant's stored status when one exists, but never a pending answer, so an
  existing client keeps the response shapes it parses, not necessarily the same values.

Since STA-1034-P2Z Zero publishes both tables. `analyzeBoards.publicSelection`
(`services/zero/src/queries.ts`) returns a selection's grant under one of the viewer's
keys with its main and judge document parts and no evidence or `["task_values", …]` parts,
`analyzeBoards.publicView` and `analyzeBoards.publicValues` return the same grant with those
parts in two reads (Delivery through Zero, below), and `analyzeBoards.publicState` returns
the same selection's non-grant row; each picks the
setup, the named partition or else the `is_default` row, never a board id. The page's
rule, in `web/src`:

- `BenchmarkAnalyze` marks its sources `shared` when the custom benchmark is public and
  not archived (`custom-benchmark-detail.tsx`); a dataset page never does. Only a
  `custom` source marked `shared` opens the two queries (`useAnalyzeBoardStatus`,
  `useZeroPublicAnalyze`), and only such a source sends `include_pending=true`
  (`boardJson` in `data/analyze-board.ts`).
- The status answers from one source (`answering` in `useAnalyzeBoardStatus`): a grant
  whose stored status parses; else a state row with `waiting` set; else, while either
  query is before its deadline, the replica; else the API. Only that source's data,
  error and refetch are returned, so no REST status is shown or asked for beside
  another source.
- A grant draws its own parts with no status or board GET, from its first view
  (`publicView`), then its later parts (`publicValues`); `publicSelection` is opened only for
  a board stored without `first_view`. Its board is read over REST, under a key of its own,
  only while its main or named judge parts hold no built document or its later parts yielded
  to REST (`viaRest`); a refusal the viewer got earlier never covers it.
- A waiting outcome asks nothing. A page that drew the board keeps it, a grant's board
  included, with the line "Scores are being recalculated; this board refreshes when the
  new statistics are stored."; any other page shows the building view. The kept board is
  tied to the viewer and selection, so a user or selection change drops it, and a refusal
  or a withdrawal that leaves nothing waiting masks it.
- The replica before its deadline shows Loading.
- The API answers with one status GET whose key holds both queries' answers, so each
  new answer asks once and no timer asks again. A pending answer shows the building
  view, and says to reload when Zero does not serve the page.
- A withdrawn grant with no waiting outcome, or whose waiting outcome then goes, hides the
  kept board and its held controls at once, until a status GET answers after the
  withdrawal, which with no grant answers under the viewer's own access, as the board read
  then does. The page forgets what it drew, so a later waiting outcome does not show it.
- Each time a grant or a waiting outcome starts answering, a count shared by every view
  of the board, never fetched or collected, goes up (`useAnalyzeBoardStatus`), and the status key and the viewer's
  own board REST key end with it (a grant's REST key ends with `grant` instead); neither
  read takes a placeholder from an earlier count, so a later
  return to the API never draws an answer from before. The first status GET after that
  return hides the kept board until it answers.
- The `benchmark_analyses` subject stays subscribed under every source; only the API
  source's read is enabled, so a report event asks nothing under a grant, and the
  report's own ask rebuilds the shared invented-claim rate.

Since STA-1034-G2 ([ADR-0125](../adrs/adr-0125-authorized-analyze-board-grants.md)) Zero also
publishes `analyze_board_grants` and `analyze_board_states` (additive in-place under ADR-0123),
and both custom-benchmark REST reads and `AnalyzeBoard` deliver authorized grants for non-public
and public-proof-failed custom benchmarks:

- `analyzeBoards.grantSelection`, `grantView`, `grantValues`, and `grantState` (`queries.ts`) select
  by `(ownerKind, ownerId)` and setup/group/partition (or `isDefault`) under `authorizedGrantKeys`
  (stripping `bench:<ownerId>` and `org_member:*` whenever `ctx.keys` holds `bench_owner:<ownerId>`)
  ordered by `(priority asc, key asc).one()`.
- In `analyze_stats.py`, `read_group_status` and `read_group_stats` skip `_public_status` /
  `_public_document` when the loaded benchmark row is not live public (`_is_live_public_row`), then
  check `_authorized_status` / `_authorized_document` using the identical `_authorized_grant_keys`
  filter and `(priority ASC, key ASC) LIMIT 1` order before falling back to `_checked_benchmark_board`.
  Pending `public_analyze_asks` lookups in `_authorized_status` run only when `include_pending=true`
  and `_authorized_grant_audience` matches a key for the non-deleting benchmark after owner
  exclusion. This includes a direct share and, while unarchived, the benchmark's organization.
- In `web/src`, `boardJson` sends `include_pending=true` for both custom and dataset status reads;
  `useAnalyzeBoardStatus` calls `useZeroAnalyzeGrant(source, enabled)` for both `custom` and
  `dataset` sources. Live public custom benchmarks (`source.shared`) stay on `public_*` while
  pending, granted, or waiting, and open `grant*` only once the public channel settles without a
  grant or `waiting=true` (keeping `grantView`/`grantState` mounted across proof-failed public
  rebuilds when pass five deletes `public_analyze_states(waiting=false)`). Non-public custom
  benchmarks and dataset sources (`source.kind === "dataset"`) open `grant*` directly (datasets
  never open `public_*`), and `useZeroLaterParts` reads `grantValues` when the grant came from the
  `"authorized"` channel.
- Since STA-1034-G4 ([ADR-0125](../adrs/adr-0125-authorized-analyze-board-grants.md)),
  `read_dataset_status` and `read_dataset_stats` (`analyze_stats.py`) check `analyze_board_grants`
  and `analyze_board_states` with `owner_kind = 'dataset'` in `(priority ASC, key ASC)` order
  before falling back to `_checked_dataset_board`, and `GET /datasets/{id}/analyze/status` accepts
  `include_pending=true` (checking `readable_group` / setup ownership before reading
  `public_analyze_asks` so non-creators never see pending for another user's custom group). Dataset
  delivery uses Zero's existing `analyze_board_grants`/`analyze_board_states` publication without
  changing `STA-967` default dataset Standard group leaderboard selection.

## Delivery through Zero

Zero publishes `analyze_board_parts` (`analyzeBoards.parts`, one board's parts, its page
evidence and `["task_values", …]` parts left out) and, since
2026-11-30 (STA-74), `analyze_board_keys` (`board_id, key`, revision `e3a9c7d1f254`); a
published benchmark's shared answer comes from `public_analyze_boards` instead (Stored
public benchmark status, above). Since STA-1392 (2026-12-22, ADR-0089) `analyzeBoards.view`
returns only a board's `["board"]`, `["tasks"]` and `["stale"]` parts, and
`analyzeBoards.values` every other part but its cells and evidence, `["task_values", …]`
included. The page opens the first and reads the second when a card needs it (above). Each query returns a board's parts only when the board
holds one of the keys in the viewer's
stored permission list (`users.permissions`), and makes no call to the API. It reads one
of those key rows and the board's parts under it, so each part is read once (2026-12-09).
`services/board_keys.py` writes the keys from the per-viewer rule, which is unchanged
(`zero_readable_boards` in `analyze_stats.py`). It asks the rule for three readers: an
account with no role and no runs, which gives the board `audience:signed_in`; an operator
with no runs, which gives it `audience:evidence`; and the board's own account (a custom
benchmark's owner, a dataset group's or model setup's creator), which gives it
`user:<account>`. The first two hold no run, so a board the rule serves them it serves
every account holding that key. A stand-in's id is new on every call (`_stand_ins`), so
no account can hold it and have its own boards and tasks answered for a whole audience
(review finding, 2026-11-30). A board goes only to the viewers it is calculated for: a public dataset group's board and
the dataset's judge pairing to every signed-in viewer, a custom dataset group's to its
creator, and a custom benchmark's board and pairing to its owner alone: an admin may not
read the owner's owner-only runs, so admins read REST (review finding, 2026-10-28). None
goes to a viewer who would see one of its tasks aliased, or whom the REST read would
refuse: the check applies the read's trial-set rule and, on a custom benchmark, its run
rule (`viewer_reads_all`, which the board read and the stored leaderboard page share), so
a run deleted since the last refresh, whose trials leave every reader's view, withholds its
boards until the worker recounts them. Public boards and the pairing count only
public-task and returned-fork trials (`public_task_trial_clause`), which every signed-in viewer may read.
Share viewers read REST: a refresh adds newly scored runs under the same `board_id`, so a
share viewer allowed it would receive runs the REST read refuses them until the next
re-check. The keys are written in the commit that stores the board (`_store_board`, timed
as `keys_ms`). The run pass asks the rule again for each stored board covering a trial
whose keys it changed (`_answer`, from the trials `store_trial_keys` returns) or whose run
it withheld (`_withhold`), listing the boards from every table of `BOARD_OWNERS`, a
dataset's rounds header too, which the rule gives no key. Since 2026-12-24 (STA-1536) a
rebuild answers the asked runs whose trials its page covers and hold no key itself, before
it stores the page (`answer_unkeyed_runs`; `okf/architectures/zero-display-sync.md`,
Stored page keys). A benchmark's boards lose their keys in the commit that starts
its deletion (`drop_benchmark_board_keys`), and the rule is asked for
every stored board at worker start (`ask_for_stale_rows`), which fills the table the
migration creates empty and applies a changed rule. A role change asks the rule again,
in its own commit, for the boards whose own account changed role (`set_role`,
`store_account_board_keys`), and takes the key lock before it writes the role, as the page
that deletes an identity does before its tombstones, in a build that signs people in (this
repository has none since STA-1061 slice 1.15): the trigger named next
locks the account's key rows in that statement, rows a key write in flight may be about to
delete. A share's revoke takes it before its delete (`remove_benchmark_share`), so a key write
that read the grant commits first and the revoke's statement drops the key it stored. An account whose stored list loses a key (a share revoked, a
benchmark it read deleted) loses its own `user:` key on every board of its own in that commit,
by the `users` row trigger `analyze_page_keys_account` (revision `a5c9e1f3b7d2`), which takes no
lock and skips a row another write holds; the ask that trigger stores has the worker ask the
rule again for those boards under the lock and write back each key that still holds. A write touches only the rows that
differ, so a key that stays sends Zero nothing. Every write that reads the rule takes one
advisory lock (`lock_board_keys`, key `analyze-board-keys`) before it lists its boards and
reads the stored keys and the rule (a board or a board's trials that a build has stored
but not committed are read once that build commits), and holds it to its commit, so the write that commits last read the
rule last (review finding, 2026-11-30: a board with no key row gave a narrowing write
nothing to delete, and an older answer could be inserted after it). Each `store_*` entry
point sends the lock statement once; the diff write (`_store`) and the listing of
covering boards (`_covering`) run under the caller's lock. Since 2026-11-30 (STA-74)
`_store` also writes the keys of each board's stored leaderboard pages
(`analyze_page_keys`, `store_page_keys`), and `_covering` lists a board by the trials its
page's evidence carries (`page_trial_ids`) as well as those it counts; which keys a page
holds, its other writers and what reaches it late are in
`okf/architectures/zero-display-sync.md`, Stored page keys. A definition mark drops its
boards' page keys in the marking commit and the clear that removes it writes them back
(`mark_boards`, `clear_mark`). The drop takes no lock and stores an ask for each board,
which the worker answers under the lock (`drain_page_key_asks`), so a key a write in flight
lands after the mark is taken back. A build takes the
lock at the end of each board's store and a run pass in its last statements. A rebuild that
answers runs first does so in an earlier commit, so no build asks for the run pass's lock
while it holds this one. The deletion's drop
takes no lock: its commit goes on to lock runs that a run pass key-shares while it waits
for the lock. It stores one ask naming the benchmark, so the worker's pass also keys a page a
build stores after the drop read the benchmark's pages. The delete instead asks the rule again under the lock once its purge
returns (`store_benchmark_board_keys`), in a commit of its own made before it locks the
benchmark's row, so a key landed meanwhile lasts no longer than that purge; after an
interrupted purge it lasts until the delete is retried or the worker starts. The table has no foreign key, since boards
live in six tables; the board rows' delete trigger (`analyze_board_parts_drop`) drops a
board's keys with its parts. The rule and its keys are the same on every lane (docker,
gke, gcpbatch). On every lane these reach a board later than REST's live rule does, and
until then Zero serves the board as stored:

- A change to who may read a covered trial reaches the board at the run pass that
  changes that trial's keys, or at the board's next build. Before STA-74 Zero asked
  `/sync/authorize` about the board every 5 s.
- A change that moves the rule's answer without changing a covered trial's keys (a
  task hidden from the board's owner alone, a model setup's selected task that no trial
  ran turning private) waits for the board's next build or the next worker start. A
  revoked task share marks the board (see the marks list above), so that build follows
  the revoke. A benchmark share, a publish or an unpublish moves no key: a custom board holds
  its owner's key alone. No write changes a group's or setup's `kind` or creator, or a
  benchmark's owner, after it is made.
- A change that commits between a build's key write and that build's commit, on a trial
  the build adds, waits the same way.
- An account the rule serves a board the stand-in readers are refused (the author of a
  task that turned private on a public board) reads REST.
- Between the migration and the worker's first start the table is empty, the status read
  says `replicated: false`, and every board reads REST.

The per-viewer rule is asked by the key writer alone (`board_keys.py`) since 2026-11-30
(STA-76), when `/sync/authorize` and its `analyze_board` kind were removed. Checking APEX's board (1,802 trials) for a contributor,
trial-set check included, takes about 28 ms. The check asks `shared_job` only for trials
outside the viewer's own and public tasks' (none on a public board): evaluated whole it took
0.7 s a call (`trial_plainly_visible_to`, 2026-10-28), when `shared_job` rebuilt every shared
run's history on each read. Since 2026-11-13 `shared_job` reads from each job outward (the
sharing section of `okf/datasets/custom-benchmarks.md`): one run's 346 trials checked whole
took 241 ms on production against 631 ms with the earlier form in the same minutes.
On 2026-12-13 a contributor's check of RandomBench's board (5,761 trials, 5,287 of them
outside those) took 4,968-5,322 ms, and Writing Output Bench's (24 trials) 5,729-9,460 ms, on
the shared database, because Postgres rescanned `shared_job`'s set for each trial instead of
hashing it. With the set read through `job_submissions` (STA-946) they took 630-850 ms and
528-675 ms, with every viewer's decisions unchanged. Since STA-895, `_left_to_lineage`,
which `_any_inaccessible` and `readable_trial_sets` share (STA-1240), anchors its second-pass `shared_job` walk to the non-null `job_id`s of the remaining
unplain trial ids via an aliased `Trial` subquery and `trial_visible_to_candidates`
(`shared_job_exists` inside the enclosing `~EXISTS`), preserving the two-statement
`trial_plainly_visible_to` split and identical authorization decisions. Since STA-868
(2026-12-23) both statements are built once per process for each kind of viewer, operator or
not (`viewer_statement` in `run_group_visibility.py`), and each check binds its own `viewer_id`
and `trial_ids`, so a kept statement names no reader and no trial. A round snapshot takes its
members from the round's own row, so its first statement is still built on each call.

The second statement (`_hidden_trials`) reads every shared job in the database whatever the board's
size, and until JIT was turned off (2026-12-24, [control plane](gcp-control-plane.md)) PostgreSQL
compiled it on every call: 4.45 of 4.56 s for a 1,680-trial page with 16,320 shared jobs, on a
scratch PostgreSQL 18 holding one trial a job. It is the likely cause of the 4 to 6 s a custom
benchmark's Model groups page took live for a reader whose own page was out of date (not confirmed
there). With JIT off, one such page read on the scratch copy takes this much database time
(median of 7 to 9 reads):

| shared jobs | the page's trials | today | the statement on its reusable plan |
|---|---|---|---|
| 1,600 | 1,600 (400 tasks) | 85 ms | 53 ms |
| 16,320 | 1,680 (20 tasks) | 132 ms | 61 ms (both statements) |
| 46,720 | 1,680 (20 tasks) | 370 ms | 136 ms |

Live had 13,258 shared jobs on 2026-12-13, so the plan is left as PostgreSQL picks it. Sending the
statement through `viewer_rows` (`force_generic_plan`), with its SQL and answers unchanged, is due
when live misses cost over 0.3 s of database time or shared jobs pass 40,000 (STA-880).

Measured on 2026-10-28 on the production copy over loopback, with Postgres 18.6
(`wal_level=logical`), the real API and `zero-cache` 1.10 and a Node client: APEX's 1,926
parts (11.5 MB of JSON) load complete in 0.51 s cold and 0.34 s warm, against 0.25 s for
REST's 17.8 MB, so on loopback the first load is slower than REST. One changed trial
reaches the open client as 4 parts, 1.1 MB, where the page re-read 17.4 MB every 10 s
while scores updated. A zero-cache stopped for 18 s and restarted under an open client
sent it nothing new and left its rows complete. Neither figure has been measured over a
hosted network.
The lineup's Collapse lineup / Expand lineup button hides or restores the selector and
export controls on every board kind. At 1280 px and wider a closed lineup keeps its guidance
and sector links. Below that width (`BELOW_DESKTOP`, STA-1233) it draws one line, the lineup's
count or that no row is chosen, and the button, so the pinned bar leaves the charts in view. There a
sector link, which shows only in the open lineup, closes it before the jump without saving
that: only the button writes the stored choice.
The controls stay mounted, preserving the open picker and export settings, and the choice
is remembered per signed-in user in this browser across boards. With none saved the lineup
starts open at 1280 px and wider and closed below it, following a resize across that width.
When storage is unavailable the toggle still works for the current visit.
The sticky bar sits below the workspace header; ResizeObserver measures both heights
so section jumps account for wrapping and the current expanded or collapsed height.
The board omits the former final calculation-method paragraph and source citations.

With no group in the address and none remembered, Standard opens on the group its list names in
`opens_group_id` (2026-12-22, STA-1240), on custom benchmarks and datasets alike. That is the first
group in the list's order that is not masked as unavailable, whose stored default board counts a
trial (`trial_ids`, the trials of its rows with a complete round) and whose counted trials this
viewer may read; a custom group's counted runs must be visible too, as the board read requires.
`first_ranked_group` (`stored_leaderboard.py`) states the rule once; it asks whether the viewer may
read the first such group alone, and only if not, all the others in one check. Null means no group qualified
or none was sought, and never which, so a refused group answers as an empty one does; the page then
opens the first group. This answer does not check the owner's judge pairing: the board read leaves
out a pairing the viewer may not read and still opens the board (STA-1296). In the page,
`openOnResults` opens the group the visit's first answer names, or the first one when it names none, and keeps that group's
id until the group leaves the list; then the list decides again. A ranked first group that Metrics drew
before the list answered is that group already. So the reader stays when another
group gets results or is listed before theirs. A choice only covers the opened group: Back shows it
again. An earlier visit's cached list opens the group it names at once; one that names none does not
decide while it is re-read. A reader who deletes the group on screen goes to the first one left. The opened group is never
written to the address, the history or the remembered choice. When it is the first group the page
makes the reads it made before; otherwise it reads that group's page and board instead. When Zero holds no
row for that page, its first read waits up to one second for a live stream that does not cover it yet (STA-1352,
[ADR-0049](../adrs/adr-0049-leaderboard-first-read.md)). Standard now keeps
the owner's leaderboard subject while Zero supplies the current page (STA-1433).
A manual pick can use that stream immediately. If the pick precedes admission,
the stream can still trigger a second read to catch a change. The Leaderboard tab
and Task QA's own start keep the first group: the leaderboard also lists rows with no complete round.

What the lineup and `selected` hold before the viewer chooses is stated under [Reading a board](#reading-a-board) (STA-1233).

Selection changes only change the lineup drawn from the stored document, up to 20
run groups, and a restored or shared selection naming more keeps the first 20 for
the lineup, Export and the Task QA handoff alike; they read nothing. The board compares
whole rows, so a run an older Metrics picker saved (`row:<id>/run:<group>`) counts as
its row there: the lineup, Export and the Task QA handoff all take the row, and the next
lineup change saves the row in its place. SE Analyze keeps run-level picks as they are.
A click on the board or on SE Analyze's run table builds on the ids the address names (`standing`
in `benchmark-analyze.tsx`), or on the drawn selection while the address names none, because each
click writes the address before the page redraws. Whether a chip, mark, name or box adds or removes
follows what is drawn, so clicking it twice before the redraw adds or removes once, and the run
table's baseline radio does nothing for a run the address no longer ticks (STA-1541).
A custom board's lineup is the URL's `compare` field, which the Task QA handoff reads. A
public board's lineup is its own `lineup` field, since SE Analyze there picks runs and
rounds in `compare`, so the two tabs keep separate selections. An old public Metrics link
that names runs in `compare` opens the board with no lineup.
Since 2026-12-11 (STA-795) the board opens on Sector (`sec-mix`), followed by Cost and tokens,
Time and speed, Outcome and quality, Consistency and reruns, and Behaviour. The six ranking cards
that previously drew log dot plots, horizontal boxplots or horizontal bars (`c-round`, `c-retried`,
`c-tenth`, `t-spread`, which `t-rank` replaced in STA-1506, `b-rank`, `r-fail`) now draw landing-style upright linear-from-0 bars via
`Card.upright` and `BarsRow` (`ranked(..., { upright: fit })`, with `BoxplotChart` removed from
`echart.tsx`), keeping `$0` self-hosted runs on the axis rather than skipping them. Upright bars
print one chart's counts, fractions, percentages, rewards and times in one form (`uprightFormat` in `chart-primitives.ts`, 2026-12-22, STA-1234: the most
precise that fits every bar's slot and shows no nonzero value as zero, else the most compact such one, with the decimals the finest value needs and a time on two
lines on every bar where one needs it; since STA-1302 a time from 1 s to 100 s in milliseconds and a token rate keep the figure in the narrowest slot,
1.05s and 4.6/s), while money, token and other units take each bar's most precise form that fits its slot; exact values are on hover. Ranked's
other printed values share their decimals too (`chartFmt`), as the reference-judge bars do (`uprightFormat`). A count, fraction or percentage `fmt` writes
with an exponent (under 0.000001 as printed) keeps that form in both, so it does not read 0; a reward under 0.005 still reads
0.00, as `fmt` prints it. The bars print two-line rotated labels (`model` above muted
`harness · reasoning`) via `chart-primitives.uprightBarOption`. Since 2026-12-11 (STA-801), layout (`rowFit`, `ROW_GAP`),
label forms (`chartFmt`, `uprightFormat`), the upright bar option (`uprightBarOption`), and the sector ring
(`sectorSlices`, `sectorPie`) live together in `web/src/components/analyze-board/chart-primitives.ts` while `board-theme.ts`
stays in place for `landing/`'s sector colour test; dead legacy chart exports in `observability-charts.tsx` and `observability-label.tsx`
were deleted with `PassLineField` moved into `benchmark-analyze.tsx`. A bar of a measure whose registry aggregate is a median
gives its Highest/Upper quartile/Lower quartile/Lowest task on hover (`metricRows`). Per round
still sums each task's mean over counted attempts (`usage.rounds`) with "Tasks summed" on hover,
and Retries and relaunches per round (`c-retried`, titled Retries per round until STA-1518) still shows only when some run group had one (`retried_tasks > 0`) in a round that covers half of its scored tasks.
Since 2027-01-02 (STA-2157), frontend `USAGE` also includes `cache_write_tokens` so `c-round` and `c-retried` offer it when a board's `usage.rounds` carries it for at least half of a run group's scored tasks (backend `USAGE_KEYS` does not yet emit it), and Cost and tokens adds a wide `c-efficiency` (`Efficiency`) `sectorRanking` card over `cache_write_tokens`, `uncached_input_tokens`, `cache_hit_rate` and `thinking_share` (hidden when none is stored on older boards; `c-cost-source` is deferred to AN-03).
Since 2026-12-22 (STA-1235) it draws only the run groups that had one, a recorded $0 included, and counts the rest under the chart ("9 run groups had no retry or relaunch.").
By task's chart draws upright bars from 0 on a linear axis, as the public page's By task does
(2026-12-01, STA-109); its table still compares by ratio where `logScale` holds over the values it shows (`taskGaps`). Where the time goes draws each part as
its share of the run group's total, with that total printed at the bar's end (it
shares only setup, agent setup and the agent working, each out of the three together, not out of wall time; grading
runs after the agent finishes, so it follows the bar as its own span, 2026-11-03; the setup parts are greys stepped by theme, `stackFills`, each 3:1 or more on the
panel), so a
run group whose trials ran 5.6 hours no longer flattens the rest. Medians of phases do not add up, so `stacked`
reads each part's `mean` and orders the rows by mean wall time, whatever the registry's aggregate. The card's title says
"mean per trial" and the hover calls the end "Mean total" (2026-12-22, STA-1224), as it can be several times the median beside it. A part a run group did not record is unknown, not
zero: its bar shares out the parts it has, its hover reads "not recorded", and a note under the
chart names it (on RandomBench, environment setup for three run groups). A part the half rule leaves out
(STA-1218) is not drawn either: the bar shares out the others, and the hover and the note give its count.
A part that passes it on fewer tasks than the run group's other parts is a different sample, and the note
names it with both counts. A fraction under 0.1 keeps
a third decimal and one under 0.001 a significant digit (a count under 0.005 and a percent under 0.05% keep one too,
2026-12-22, STA-1234), so a stored edit share of 0.0002 does not
print as 0.000, nor one of 0.0005 as 0.001, and RandomBench's failure rates of 0.0121 and 0.0144 no
longer both print 0.01 (2026-11-02). Axis ticks print to three significant digits, so ticks at
0.010 and 0.015 are told apart too.
A run group is named by its model and effort, and so is a model board's row (2026-11-02,
the principal: a model group shows the model it holds). Where two share that name, each gains
the next part that tells them apart: harness, provider, harness version, full model name, a
model group's saved name, then its key. A part every same-named run group shares is skipped, so
RandomBench's four Terra run groups read "Terra 6.1 xhigh · c0347cd33" and the like. A run group
stored with the effort `provider_default` reads the level it ran at ("Haiku 5.5 medium"), from the
configuration's `effort_label` (the API's `effective_reasoning_effort`, null on a row with no level), else "default effort";
`effort` stays the request the rows match on. When a default that ran at medium and a requested
medium would share a name, the next part is "not requested" or "requested". A board stored before
`effort_label` reads "default effort" until the effort backfill rebuilds it. A
chart cuts a name at 180 px (a narrow row chart at its own width less 24 px, below)
and shows it whole on hover, the grader dumbbell's axis included, and "By task" task names lie flat, cut at 88 px. Where two orgs share a task name,
the axis prints org/name less the start every such org shares, so Writing Output Bench's
`writing-article/wordcraft` reads `article/wordcraft` instead of every task cutting to
`writing-ar…`; tooltips and sentences print the full name. A model board's text says
"model group" wherever Standard's says "run group" (`say`), in captions, (i) help, empty
states, tables and the lineup bar. Chart cards use light paper in both themes. The sticky lineup follows the app theme.
The lineup picker’s checkboxes and run group marks share the same selection handler.
Dismiss chart help with Escape or by tapping or clicking outside it. Every chart's (i) explains the chart where the card
names one (`card.info`), and the measure it draws otherwise. A card that draws some lineup
run groups but not others names the missing ones under it ("No value here for: …"), and
so does a card that draws none of them; one the half rule leaves out has its count
beside its name ("Argon 4 high (57 of 362 tasks)", STA-1218). Upright bar rows give these notes the row's width while
the chart keeps its fitted width, so few bars do not narrow the text. A Ranked row of a run
group scored on only some tasks prints no coverage note beside its value; its hover card's subtitle
carries "(n/N tasks)". One whose
measure passes the half rule on fewer tasks than it was scored on (368 stored rows of complete run groups, mostly cost and
grader criteria, 2026-11-01) prints "recorded on n of N tasks" (`board-charts.shortOf`, from `covered_tasks`).
Every run group keeps one colour on every card, set by its place on the board, so joining
or leaving the lineup never repaints it. The lineup adds weight instead: its members are
drawn heavier and labelled, and stacked bars dim the rest to 0.65 opacity, with a line of the panel's colour parting every segment but one under 1% of the axis (2026-12-22, STA-1234).
A card with an All/Lineup switch draws only the lineup while the lineup holds at least
one run group but fewer than the board, and every run group when the lineup is empty or
holds them all, so narrowing the lineup to one run group shows that run group on its own, as a figure
("One value is a figure" under "Rules that hide").
Pressing All or Lineup on a card keeps that card's choice as the lineup changes; the other
cards keep following the lineup. With no lineup chosen, the lineup bar says every chart
shows every run group "except one set to Lineup". Coverage, both By task cards (`t-task`, Time and speed by task, and `b-task`, Behaviour by task), Tools called,
pass@k and Gap on shared tasks use every group as their lineup under All (`widens`).
An explicit Lineup with no groups stays empty in Chart and Table. Where All has matching
values, the card says the lineup is empty and offers Show all in place of the add-group prompt.
On custom benchmarks and datasets, including Model groups, an empty Lineup result offers
Show all when the card can display a result under All. This uses the current board, measure,
picker settings and search. A measured zero counts wherever the chart can draw it. An empty
search result across the board offers no action. Show all selects All on that card, leaving
the lineup and other cards alone. Choose Lineup to return.
The discrimination chart
shows 30 tasks at a time with a slider, since RandomBench's 254 tasks drew a 7,780 px task heatmap. Long lists under a card (measures
holding one value, measures recorded on too few tasks, saturated tasks) open from a one-line count. Rank intervals say "tied"
where run groups share a stored rank, whose chance of first counts the ties.
Since 2026-11-30 (STA-110) one picker offers reward: since 2026-12-01 (STA-109) the What the
benchmark is made of card's (`sec-mix`), which lists the sector measures (`analyze_sectors.KEYS`); the
Each run group in each sector table (`sec-grid`) that offered them before is gone.
The Outcome and quality card Agent precision, recall and F1 (ANALYTICS-UI-3) offers the
exact stored `reward:precision`, `reward:recall` and `reward:f1` keys in that order, each when the
half rule passes it for some run group (STA-1218). It uses the existing reward-dimension eligibility rule above,
without new projections or board parts, on Standard, model and custom boards. Each bar
is the mean of the measured task means, ranked best first, with a zero-based linear axis
for nonnegative values. Recorded zeros and ties remain; missing values are not inferred,
and `findings` and derived answer-key metrics are not offered. The verifier defines its
measure (recall can be weighted). The single-measure chip remains visible, All/Lineup
chooses the groups, bar hover gives task and trial counts, and (i) gives group coverage.
No other picker offers a grader's reward dimensions, and the board stores no `judge:`
criterion or Rubric row. Failure signals offers the failure rate and the registry's
Reliability rows, Time and speed's By task offers the registry's timed Efficiency rows (units `seconds`,
`milliseconds` and `tokens_per_second`, `TIMED` in `board-cards.tsx`), Behaviour's
cards offer its Behaviour rows, and Per round and Retries and relaunches per round offer the round usage.
On Standard and Model groups for custom benchmarks and datasets, Time to first token by
configuration offers the measured `ttft_p50_ms` and `ttft_p90_ms` rows (STA-971, ADR-0035).
By task shows each task's mean of the measured trial percentiles for that configuration.
The configuration card ranks the stored median of those task means (`configs.value`),
lowest first. Hover gives measured task and trial counts. The two cards keep independent
scope and measure choices. By task keeps a single measured cell selectable; the configuration card
follows the half rule (STA-1218). Both draw a zero.
Since 2026-12-23 (STA-1506, [ADR-0089](../adrs/adr-0089-analyze-first-view-parts.md)) Time and speed opens on
Ranked (`t-rank`), over its timed rows but the two first-token ones, and Behaviour on its own Ranked (`b-rank`);
both By task cards fold under Show detailed statistics. The two Ranked cards and the first-token card share
`sectorRanking` in `board-cards.tsx`: `RankedBars` draws each run group's stored figure over the whole board, and on
a board with sectors the axis buttons and chips of What the benchmark is made of (`useSectorPick`, one piece for
all four cards) narrow it to a term, drawn by `termScores`. A term's figure comes from the stored cells where the build
writes them (`KEYS`, the same measures on every axis), else `foldedAxis` works it out from the task values by the
measure's `config_aggregate`. One stored cell that holds its aggregate, on any axis, makes the measure a stored one: its
chips never wait for the task values, and an axis where no task has a value of it shows none. A bar's
hover names the measure with "median" or "mean" (`typicalLabel`), and the card's (i) says it too, as What the
benchmark is made of does for a median. Ranked took over the card Median wall time per trial (`t-spread`).
The page's code names no grader criterion or benchmark. Apart from the two first-token
measures and three native reward dimensions, the measures it names itself (reward, cost, time, pass@k and the like)
are ones every run records. An every-effort preset groups run groups that agree on
model, provider, harness and harness version and differ in effort, and is offered only
where a group holds two efforts; two presets with one short name are told apart by the
harness, then the provider, the version and the full model name, by the same `distinguish`
rule as the board's labels. The Grader agreement cards read the benchmark's stored
`pairs`: each lists every two graders of a case as `a vs b`, and the side-by-side chart
draws only this board's run groups, matched by row id, since the pairing spans the
benchmark's groups; each takes its run group's colour. Export writes the lineup's run groups from the
trials the board lists for each (`trial_ids`), read again after a recalculation
(`computed_at`). On a model board each row is read under its group (`group:<key>`) and
its configuration carries the group's name (`model_group`), so two groups of one model
export as two configurations. On a custom board each execution carries the run and job `trial_runs`
names; a public export names no run, since the community pool has none. A trial in the
configuration's `replaced` or `relaunched` exports with `is_current: false`, so the export's own statistics leave
it out as they do any replaced attempt. An `agent` failure launched again no longer counts there as reward 0,
so an export's mean reward can rise (STA-1518). A board export
records no row filter, since the board applies none. A Ranked card over a measure with no better direction (`neutral`, such as
tool calls) still sorts largest first, and its subtitle says the
order is by size alone. The Trial outcomes stack has a Scored, refusal segment beside Scored, no answer, a Failed (grading)
segment between Failed (agent) and Failed (system), and an Unscored
segment for an attempt the projector classes `unscored`; its x axis is named Attempts (STA-1514, `outcomes`). A stacked card starts its bars under every row its
legend wraps to (`belowLegend`; under 480 px the phone layout below does), so a phone's legend never covers the first
run group. A pair of graders too small for either agreement level
(fewer than three run groups and five cases) gets a row naming its counts, and a pair with
only one level gets a row naming what the other needs. No card draws a line series but the
frontiers' dashed step and the grader cases' y = x diagonal (`judgeCases`); Head to head also keeps its zero
reference line (2026-12-01, STA-109; an interaction plot per task, a coverage curve and pass@k lines before). Each "By task" chart (`board-bars.TaskBars`) is a
search box over a task select and one upright bar per measured group in scope, its mean on the task picked
(`board-charts.taskBars`), sized by `rowFit` as a ringless row; hover gives its trials there and, where the
board stores them, the field's median and range on the task. The select lists the tasks some group in scope
has a value for, in the table's "Where they differ most" order (`taskGaps`). The chart opens on the typical task
(`typicalTask`, 2026-12-22, STA-1235): of the tasks the most groups in scope have a value on, the one where those values lie
closest to each group's own stored median, relative to size (`apart`), so a costly group does not outvote cheap ones. It looks only at
tasks whose bars print two or more different values (`tellsApart`, 2026-12-22, STA-1302), and at every task when none does, as with one
group: on RandomBench most groups' median is 0 skill calls, so the nearest task drew every bar at 0.00. A search
opens on its first match, unless the task the reader picked is still listed.
The task of largest gap, where it opened before, is an outlier by construction: on RandomBench its longest wall time bar was 172
times the middle one, against 3.5 times on the typical task. The table still opens on that order, which its pressed button names. Share of tasks at or above τ
(`CoverBars`; named Coverage (Cover@τ) until STA-1514) is a Line τ select of every
stored line, opening at 0.50, over each lineup run group's share of tasks reaching it (`coverBars`).
pass@k (`PassBars`) is a pass@k / pass^k switch and a chip per stored k over each lineup run group's
rate at the board's pass line (`passBars`), opening on the largest k every lineup run group that reran
stores. A card's `chart` draws these pickers where `build`'s chart would be, handed the card's `draw`.
Since 2026-12-11 (STA-795), no card renders card-face `sub` or `why` body text (UI rule 2; `Card`
carries neither field, and `SectorMarks`, `SectorRanks` and `SectorBalanced` dropped their footer
captions): every card's explanation lives in its `(i)` `Info` tooltip through `card.info` and
optional dynamic `card.detail`, while `sec-gate` keeps no `(i)` button. Dense tables -- the three
sector breakdown tables (`sec-marks`, `sec-ranks`, `sec-balanced`), `Tools called` (`b-tools`),
and the `Head to head and significance`, `Grader agreement` and `Tasks` sections -- fold under one
`Show detailed statistics` `<details>` toggle below the main sections (while the `c-frontier` and
`t-frontier` Pareto scatters stay in the main view). Folded section anchors (`data-docs-target`)
stay mounted inside the `<details>` so `DocsProvider.showInApp` opens the ancestor `<details>`,
which a `MutationObserver` on its `open` attribute syncs into React state, and clicking a folded
sector's jump link under the lineup opens the fold as well. Output speed is drawn in the Time and speed sector. The tables built on `Table` and `PagedTable` read words from the left and figures from the right (`headClass`,
`cellClass`; a column of words is marked on its heading, `{ words }`, so a renamed heading keeps the mark) and never break a figure over lines. They and the grader table scroll sideways in a `.table-scroll` frame, where
`globals.css` hands the bar to the app's `::-webkit-scrollbar` rules: Chromium draws that bar at all times (measured with overlay
scrollbars on), and Firefox and Safari are unmeasured. A head-to-head interval prints two decimals, or up to six where an end would otherwise read as zero (2026-12-22, STA-1234).
Each chart gives screen readers its data (ECharts `aria`), or the
reason it has none, under its card title, and a grader-pair card's (i)
explains the card, since the pair it shows has no description of its own. A frontier card with nothing to
plot says why. An empty lineup offers Show all when another group can be plotted and
asks for a group otherwise. Values all zero or missing say a log axis needs a value above zero, and a
card with a group left out for coverage and none to draw says no group has a cost (or waiting time) above zero on at
least half of its scored tasks. The waiting-time frontier's caption and axis name its x value
as the stored frontier row's point holds it: the median across the point's tasks of each task's mean wall time.
Since 2026-12-22 (STA-1220) both frontier scatters are half-width cards. Time to first token by configuration was
one too until STA-1506 made it wide, as both Ranked cards are. A half card with no neighbour
spans the row (`alone` in `analyze-board.tsx`), and a wide or lone card keeps that span when it can offer none of its
measures and draws no chart. Each scatter names every run group it draws in one column right of the
plot (`frontierScatter` in `board-charts.ts`), highest reward first, with the group's swatch and a line in its colour
to its dot. ECharts' `moveOverlap: "shiftY"` keeps the names apart, but only when a label's layout also sets x or y.
The scatters' labels set neither before this change, so names printed over each other. A name is cut at 180 px
(`NAME_WIDTH`) at every width. The chart is 440 px tall, and taller from the 29th run group drawn, at 15 px a name
(`NAME_LINE`). A name outside the lineup and off the frontier used to be hidden where names collided; now every name
is drawn. The x axis runs from the lowest to the highest drawn value with 15% to spare at each end (`fittedLogAxis`),
or out to the nearest ticks when fewer than two fall inside. Since 2026-12-22 (STA-1234) the reward axis runs from the
lowest dot or interval end less 0.01 to the highest plus 0.01, each rounded out to 0.05 and held inside 0 to 1; until
then it rounded to a tenth and added another, so RandomBench's 0.49 to 0.73 sat on an axis from 0.3 to 0.9. Cost ticks are 1, 2 and 5 of each power of ten. Time
ticks are 1, 2, 5, 10 and 30 of each second and minute, and 1, 2 and 5 of each power of ten of a second below 1 s and
of an hour from 1 h (`logTicks`). This holds on Standard and Model groups, for custom benchmarks and public datasets
alike.

Since 2026-12-22 (STA-1278) a chart measured under 480 px wide is laid out for a phone. `EChart` applies
`chart-primitives.narrowed` at its own width; at 480 px and over, before it is measured, or for a shape the rule does
not name, the builder's option is drawn unchanged (at a 1440 px window a half card's chart is 662 px).
A row chart (an inverse category y axis, one value x axis, and bar, scatter or custom series) stands each name above
its row with the row's figures under it, taken from the right-hand value column or else from the bars' end labels,
which are then hidden, so the plot spans the card. It sets the top margin from its own count of legend rows and drops
a stacked chart's `belowLegend` width rules, which would reset it. A figure wider than the card less 24 px breaks at its double
spaces and a longer axis title at its spaces; a name wider than that is cut and shows whole on hover. Where two rows share a name no figure moves: end
labels stay at their bars, and a chart with a right-hand column is drawn unchanged. The gap matrix makes each cell as
wide as its longest line plus 12 px, wraps its names in a 100 px column, and scrolls sideways in its card when wider
than it. Below 640 px a card's (i) box spans the card's header. A frontier scatter, the one scatter that ties names to dots
with label lines, gives its name column up (2026-12-22, STA-1234): the names stand in a legend under a full-width plot
440 px tall, dots are 7 px and 9 px in the lineup, and a legend entry is its dot's series, so a tap picks the group as a
tap on a name does (`namesUnder`; the click path is `echart.tsx`'s `legendselectchanged`). A name too long for the card
is cut there and shows whole on hover. Upright bars, rings and difficulty against discrimination are drawn as before.

A chart with nothing to draw is not drawn. `EChart` prints the reason (`Built.empty`) as page text, in a space at least
as tall as the chart, with lines of at most 520 px that wrap to a narrower card. Until 2026-12-22 (STA-1291) it was
canvas text in a box 520 px wide, which a phone's card cut at both ends.

## Rules that hide or relabel results

These apply to every lane's runs alike: the board reads the group leaderboard's rows, and
neither `visible_run_scope` nor the trial-set rule has a lane condition.

- **A run's scores reach a saved group's stored leaderboard page, its statistics and the
  public listing when the run ends (2026-11-17).** The run's scores ask no pass while a job
  of the run is pending, running or failed and awaiting its automatic retry, so the stored
  page keeps its last figures, unless a pass another event asks runs meanwhile, and a group
  with none shows as building; a viewer the stored page does not serve reads the leaderboard
  live and sees each score as it lands. This holds on every lane, for custom benchmark and
  dataset groups, their model setups and the public listing.

- **A published benchmark's shared board stops being served when its grant is withdrawn
  (STA-1034-P2).** An unpublish, an archive, a loss of access or a rebuild's new parts
  withdraw the grant at commit. The next status or board read then answers under the
  reader's own access. Since STA-1034-P2Z the page hides the board it drew from the
  grant and its held card choices until a status GET answers after the withdrawal, and
  shows the building view while that answer is pending. After a change only a rebuild made
  (revision `5b0e71c4da92`), an open page keeps the charts it drew and says they are being
  recalculated until the next grant, and still hides them at once if access is lost
  meanwhile. This holds on every lane.
- **No judge criterion, criteria count or Rubric row is stored (2026-11-30, STA-110).** Once
  STA-110 removed the Quality cards, no card read the `judge:`, `criteria_passed:`,
  `criteria_scored:` or `criteria_pass:` keys, `criterion_pass_fraction` or `criterion_all_pass`,
  so the projector and the board compute none of them, on every lane.
- **The Sector section shows only on a board with 30 tasks labelled by domain and three
  domains of five or more tasks (2026-11-04).** Otherwise the board says so with its counts.
  A sector under five tasks keeps its chip and slice, marked thin, and is never marked strong or weak, ranked or
  counted in the balanced score. Since 2026-12-22 (STA-1235) picking it on What the benchmark is made of draws no bars: the card says how many tasks it has
  and how many it needs, on every measure. The public page draws none too, in the Analysis tile or in See more's tiles but By
  task. RandomBench has two such capabilities, of 3 and 2 tasks. This holds on every lane. For a viewer who cannot see one of a sector's tasks, a
  sector of fewer than three tasks keeps its count and loses its figures
  (`analyze_stats._trim_hidden_sectors`), since a mean over so few would reveal that task.
- **Strong and weak sectors offers only the axes with a mark (2026-12-23, STA-1505).** The web's
  `markedAxes` (`board-sectors.tsx`) keeps an axis where some sector is marked strong or weak for
  some run group, and keeps none on a board without `shuffled_marks`. The `sec-marks` card shows
  when the board passes the Sector gate and that list has an axis. Its switch offers those axes
  alone, so with one marked axis it opens there with no switch. This holds on every lane. On
  2026-12-23 RandomBench's Model groups board had a dash in both columns for all 16 rows on each
  axis, the table this rule leaves off.
- **"What the benchmark is made of" is one card: a measure switch, an axis switch and term chips, then a row of the ring beside the
  picked term's bars (2026-11-14, pair chips until 2026-11-15; a table beside a ring, and a separate scores card, before;
  the measure switch since 2026-12-01, STA-109, which removed the run group by sector table).** Its
  title is its only text about its figures: the card registry's `why` is optional and the frame
  draws no empty `sub` line, so this card has neither. The chips use `chip(on, { tight, muted })`, with less
  padding than the board's other chips; `muted` keeps a thin term's chip text grey, pressed or not. One function sizes the row, `chart-primitives.rowFit(n,
  width, { ringed, chars, notice })` (2026-11-14, the owner's fourth round: bars against the right edge, a ring
  that grows into the space they leave, room for 20 run groups). `SectorMix` measures the
  row's width with a `ResizeObserver` before paint and lays it out from the fit: ring and
  bars side by side, 40 px apart (`ROW_GAP`), when the row holds the ring's 320 px least
  twice plus the gap (680 px); stacked, ring over bars, below that. Beside the bars the ring's chart is
  28% of the row tall (`RING_SHARE`), held to 320 to 472 px (`RING_MIN`, `RING_MAX`), at any
  run group count. Stacked, it is the row's width or 472 px. A run group's slot is the
  room for bars (the row less the ring and the gap when side by side, the whole row
  when stacked or without a ring axis) less the plot's 16 px sides, split by `n`, held to 38
  to 64 px; each bar is three-quarters of its slot, rounded, and the gap the rest. Beside the ring the bars also thin to leave its box 120 px more than
  that height for the sector names (`RING_NAMES`, `rowFit`'s `spare`), never into scrolling. The bars
  block is the row's last part, exactly `n` slots plus 16 px wide, or the room when its bars
  need more, and only then (slots at 38 px) its frame scrolls sideways. The app draws no edge
  fade on any scrolling frame, this one included. The ring's box is the row left of the bars and the gap (half the row beside a notice, the whole row stacked). The Axis switch, Domain first and pressed on open, sits
  above the chips, outside the ring (in the ring's hole from 2026-11-14 to 2026-11-15). The switch and
  chips are its controls: a pick redraws the bars and lights the term's slice in the ring
  (`axis.terms.indexOf(term)`, handed to `EChart`'s `highlight`); a switch of axis returns the chips to All, and a
  pick left on one axis is gone when the switch comes back to it. Nothing in the ring is a click target. The Axis switch
  offers every axis with terms (`mixAxes`); the ring shows only on an axis with primaries (domain and capability), where
  each task counts once, and an axis without primaries (environment) draws its chips and bars with no ring, and All's bars when no
  term has a cell of the measure. The card is not shown (`sec-mix`'s `show`) on a board with no axis with terms. The measure
  switch lists the measures the build stored sector cells for (`analyze_sectors.KEYS`) and the half rule passes for some
  run group, over the board or on a term (`sectorCovered`, STA-1218), in the board's measure order
  (`INFO`), with any key missing from `INFO` placed after every key it names (2026-12-01, #3104's follow-up), so reward comes first even when
  the first cell stored is cost, as cells skip a measure a run group lacks, and
  offers reward alone when no cell is stored, since a card with an empty list is dropped and the ring would go with it; a term gets a chip
  once the half rule passes a run group's cell of the measure picked there (`cellCovers`), and its bars are those cells (`termScores`), All's each run group's
  own `value` over the board (`overallScores`), so a term, All and the ranking cards use the registry's aggregate for a measure
  (STA-1224). A board stored before 2026-12-22 has no `value` on its cells, so its bars, on a term and on All, are means until it is rebuilt. A term bar's hover names its scored tasks for reward or tasks
  measured otherwise, and its 95% interval where the cell stores one. The sector table, the card naming one sector under
  the ring and the slice pick are gone; a thin term draws no bars and gives its task count and the least it needs instead (`termScores`, 2026-12-22, STA-1235). Every sector is a slice, plus a translucent grey "No label" slice for unlabelled tasks, so the
  slices sum to the board's tasks (`chart-primitives.sectorSlices`), and that total sits in the
  ring's middle, in the larger size only under 1,000 tasks so four digits stay inside the hole. `chart-primitives.sectorPie(v, axis, size, definitions, width)` draws the ring `size` px tall in a `width` px box, the `ring` `rowFit`
  gives `SectorRing` and its box, starting at 90 degrees. Its outer radius is 22.5% to 33% of `size`, smaller in a narrow box to leave a 90 px name column and a
  10 px leader each side (`RING_EDGE`, `RING_NAME`, `RING_LEAD`), and its hole 56/88 of that (`RING_HOLE`). A slice whose name has every word fitting that column
  is named outside the ring with its share while its side's names, at 12 px a line, stay within `size - 2`: ECharts squeezes a longer column and `hideOverlap` then hides a
  name, share and all. The lines go to ECharts already broken and uncut (`overflow: "none"`): zrender's own wrap can give a space a line of its own, and the pie's default
  cuts a line 1 px short of its width. Where the box shrinks the ring the names are also
  aligned to the box's edges, since along a small ring ECharts pushed one over it;
  any other slice carries its share inside it where its arc spans a 28 px label (`RING_LABEL_PX`), printed in whichever
  of the theme's text, page (`--bg`, `Theme.bg`) and panel colours
  has the highest WCAG contrast on that slice (`board-theme.inkOn`, with `contrast`
  laying the translucent No label grey over the panel): the dark page is darker than its panel,
  and the light panel is white on a gray page (2027-01-01), so each gives its theme's second ink,
  as the landing ring does since 2026-11-14 (white on amber and pink had read at 2.0 to 2.8:1). `labelLayout.hideOverlap` drops any label that would
  collide, name or share. Hover, or a tap on touch, shows the original pie's card: the sector's name,
  registry definition, tasks and share. The ring is also a focusable group ("Sectors by
  <axis>"): ArrowRight and ArrowLeft step that card through the slices with `EChart`'s `tip`
  (ECharts `showTip`, `hideTip` on blur), and a hidden list it is described by names every
  slice with its tasks, share and definition, the No label slice included. A visually hidden polite live region
  (`aria-live="polite"`, `sr-only`) says the slice the arrow keys reach, its name, tasks and share, and empties on blur
  (2026-11-14); nothing visible changes. Slices run largest first and take sixteen sector colours per theme by place, eight
  hues (`board-theme.SECTOR_HUES`) then a second step of each (`SECTOR_SECOND_STEPS`, in `SECTOR_STEP_ORDER`; the landing ring's
  too), parted by a 2 px panel-colour border, so no two of up to sixteen slices match; the slice hovered or picked keeps its colour
  and grows by 6 px (on the landing ring the hovered one, by 5 px, its pick staying an outline). Three greys from 2026-12-22,
  STA-1234, until 2026-12-23, STA-1504. A sector's colour follows its place and says nothing about it. The ring
  keeps its own chart hub, so its hover highlights no run group elsewhere; `EChart` no longer
  takes `onHover`. Every sector name on the Sector tab (the term chips,
  the strong and weak list and the order table) shows the term's one-line registry definition on hover
  (2026-11-06, one `SectorName` helper). The definitions come from the taxonomy endpoint the
  benchmark form uses (`GET /custom-benchmarks/taxonomy`, `useTaxonomyRegistry`); if that
  read fails, the names show without them. Every board kind with a Sector section.
- **The composition card has no label columns and no capability drill (2026-11-13).** A
  slice's share divides its tasks by every sector's tasks plus the unlabelled, the board's
  tasks. The web dropped two columns, with their "?" cards, before the table itself went
  (2026-11-14). "Unsure labels" counted primary labels under
  `TAXONOMY_CONFIDENCE_BAR` (0.75), a score the classifier reports for its own label and not
  a measured accuracy. "Also tagged here" counted secondaries at 0.90 or more.
  Since 2026-11-14 `analyze_sectors` writes neither count on a term, and `labels_query`
  (formerly `LABELS`) does not read a label's confidence. The web schema names neither, and zod strips unknown keys, so
  a board stored before then, which carries them, parses as a rebuilt one does.
  The term bars (pair bars from 2026-11-13 to 2026-11-15) replaced the "Capability inside each domain" switch and its table.
- **The composition card draws one term's scores as bars (2026-11-13, a pair's until 2026-11-15; its own "Scores by
  domain and capability" card until 2026-11-14).** The bars sit beside the ring (under it on a phone) on every board
  kind whose Sector section passes the gate. The card has one chip per term of the switched axis that some run group has a reward cell on, most tasks first as
  `analyze_sectors` writes them (one per `cross` pair until 2026-11-15; `cross` is still written and parsed, but no
  card reads it). A chip gives the term's task count and shows its registry definition on hover
  (`SectorName`). A term's name is the board axis's label, else the taxonomy registry's
  (`useDefinitions("label")`). An All chip comes before the terms and is selected first (2026-11-15,
  the owner's ask to see who leads overall); it counts the board's tasks (`sectors.gate.tasks`) and lights no slice. The pick
  is the card's own state, so a lineup or pass-line change keeps it, and a pick a rebuild drops falls back to All. An axis
  with no scored term shows no chip, All included, and draws the ring alone. `board-sector-charts.overallScores` builds All's bars from each run group's
  `m.row("reward", id)`, the Outcome card's figure, through the same `ranked(..., { upright: fit })`; a bar's hover gives
  its "Scored tasks" as the run group's task count out of the board's. Both print their measure in
  `board-model.barUnit`'s unit, so a sector's failure rate is the percent Failure signals prints (2026-12-22, STA-1234).
  `board-sector-charts.termScores` builds the bars: each run group's reward cell on the term (its `cells` row with that
  `term` and key `reward`) goes through
  `ranked(v, rows, "reward", { upright: fit })`, where `fit(n, chars)` is the card's `rowFit` for the
  `n` bars drawn and their names' lengths, and comes back on `Built.fit`, so colours (`colorOf`, by the run group's
  place on the board, grey only for an id not on it), labels, lineup marks and cross-card
  hover match every other chart. Since 2026-11-14 the bars stand upright, taken from the
  upright bar design drafted for the public Benchmarks page (landing's `barOption` draws the
  same upright form, but the two share no code): best first from the left, the
  mean above each bar (below one under zero, which hangs from the line), each run group's
  whole name hanging under it, leaning to read up (`NAME_LEAN`, 20 degrees off vertical, so ECharts
  rotates it 70; never cut) on two lines with no swatch, the model over its muted harness and reasoning
  (`uprightMarkup`), a 0 to 1 axis with
  dotted lines every 0.25 and no tick labels for a rate or reward where higher is better; one where lower is better fits its own values from 0 (`ranked`,
  2026-12-22, STA-1234). Since 2026-12-22 (STA-1035) every upright chart on the board has the same
  240 px plot (`PLOT_HEIGHT`, the public page's least plot) at every width, and the chart is that plus the 26 px the means
  use and the band the longest name needs: the 10 px margin, cos 20 degrees of its length and sin 20 degrees of its two 13 px
  lines (`nameDrop`). Until then the chart was 472 px tall and the plot took what the names left, 343 px beside a ring drawn
  339 px across on RandomBench at 1440 px and 285 px across at 390 px. The ring is drawn across 45% to two thirds of its
  height, so on a phone it is well under the 240 px plot (142 px across in a 316 px row).
  A leaning name reaches left of its bar by sin 20 degrees of its length, at about 7 px a character, and cos 20 degrees of
  one 13 px line, since the tick sits between its two lines (`nameReach`), so `rowFit`
  takes each name's length, left to right, and widens the bars by `lean`, what the first names reach past the plot's
  8 px side. The lean comes out of the bars' room in every layout, never the ring's: beside the ring that room is the row
  less the ring and the gap, and stacked or with no ring it is the whole row. `rowFit` takes the widest slot, from 64 px
  down to 38, whose bars and lean fit that room, less beside a ring what its names need (`spare`), so the ring keeps its height however long a name is and the bars scroll
  only at 38 px slots. The grid starts `lean` px in and drops `containLabel` for ECharts 6's
  `outerBoundsMode: "auto"`, which keeps the names inside the canvas (so never under the ring or past the card) and
  shrinks only the plot's bottom for them. The bar and slot are `rowFit`'s, so `Built.w` is its `chart`, the run
  groups times the slot plus 16 plus `lean`; `EChart` draws a chart that names its
  width at exactly that width, not stretched to the card, in a frame that scrolls sideways
  when the card is narrower. The frame clips only when `Built.fit.scrolls` (a width with no fit always scrolls), so an
  unscrolled bars block as narrow as one 80 px bar never cuts its hover card. For unscrolled bars that card drops ECharts'
  `confine` and takes its own width (`width:max-content`, up to the shared 340 px), since inside an 80 px chart it would
  wrap to 80; beside the ring, against the card's right edge, it opens left of the pointer, and stacked and centred on a
  phone it centres on the bars. Scrolling bars keep the confined card, which their frame still cuts when it is wider. `upright` changes only `ranked`'s bar
  series; its log and interval charts draw dots sideways as before. The card has the board's All / Lineup switch (`scope: true`) and follows
  the lineup until it is pressed, so `termScores` takes the run groups from `scopeIds` as
  the ranked cards do. A run group with no cell for the term has no bar, and a lineup member
  without one is named under the chart. An empty chart in place of the bars (an empty Lineup) flexes beside the ring
  and, since 2026-11-14, takes the row's width when stacked, as the ring's column does; its wrapper had been 0 px wide
  on a phone, so the notice never drew. Beside the ring its words wrap within the remaining width (STA-1291). `rowFit`'s `notice`
  option keeps the ring at 28% of the row beside that notice; with
  nothing built (no term has a score) the row stacks and the ring stands alone at up to 472 px, as on the public page.
  A bar prints its value alone, even over fewer of the
  term's tasks than the chip's count, and every bar's hover card has a Scored tasks line, "n of N". `n_tasks` counts reward cells, which come only from scored
  attempts, so a task the run group ran and only failed is outside it; the wording says
  scored, not ran, for that reason. A board stored before cells carried `n_tasks` draws its
  bars with no Scored tasks line. Each chip's accessible name is "Term, N tasks", so the
  count never runs into the name, and its description is the term's registry
  definition (`aria-describedby` on a hidden sibling): a button's children are
  presentational, so the nested `SectorName` titles never reach a screen reader there.
  `BoardCard` hands every `table` card a `draw` function that renders a built chart with the
  key and notes a chart card gets, and this card draws its bars through it. With no scored term on
  the axis the card draws the ring alone, with no chip and no line. The Sector section carries
  `data-docs-target="analyze-sectors"`, the anchor for the Analyze guide's Sectors section. Every other
  board section carries `data-docs-target="analyze-<id>"` the same way (a required `docsTarget` on its `SECTORS` entry in
  `board-cards.tsx`), each bound to its own heading in that guide, which uses the name the board gives the section.
  Their `DOCS_TARGETS` rows carry `view: "analyze"`, so revealing one from another tab clicks the page's Analyze tab
  (`okf/architectures/docs-rendering.md`). A test mounts the stored board and checks that each `SECTORS` entry draws a section with `id="analyze-<id>"`,
  its `data-docs-target` and `tabindex="-1"`.

- **Only complete rounds enter Analyze statistics, sectors, and model board counts (2026-12-15, STA-867).**
  Across every execution lane (local, Docker, GCP Batch, Modal, Daytona, and CLI imports) and every board surface (Standard Benchmark, Standard Dataset, Model Benchmark, Model Dataset, and Public listings):
  `_selection` admits only complete rows (`completed_rounds > 0`), omitting incomplete rows from `document["configurations"]` and `analyze_board_configs` while keeping full partial progress on the stored `row.page` and `page_trial_ids`.
  `compared_set` returns only complete configurations with no leading-incomplete fallback.
  Public listings keep positional alignment with leaderboard `items` by returning `None` from `_item_keys` for omitted incomplete rows, yielding `None` means and null measures in `analysis`, `measures`, and `bytask` parts while keeping `STRANGER` scope free of owner state.
  After a complete round, `_selection` collects digests, tasks, board-wide sampled `(task_id, task_version)` pairs, runs, and per-row `row_runs` only from `included=True` evidence.
  Analyze `meta` derives `harness` and `harness_version` from included `original_configurations` via `merged_field_label`, and `effort_label` from a build-only `PrivateAttr` (`BenchmarkLeaderboardRow.included_effort_label`) computed in `merge_original_configurations` from `observed` levels of included digests only (retained across `_model_rows` rewrap, never serialized on `row.page`).
  A partial next round does not freeze every board field unconditionally: same-pool unpositioned failures/voids (below), global per-digest `ConfigurationObservedEfforts` updates on an already-included `PROVIDER_DEFAULT` digest, and upstream graded replacements for an existing ordinal (`eligible_round_trials(ungraded=False)` regrades or Dataset existing-ordinal higher-version replacements) still update the board, while partial next-ordinal graded samples (`included=False`) stay out until the next round completes.
  On the web Analyze board, legacy boards without `full_rounds` keep their truthful legacy wording and `All compared` model preset; rebuilt `full_rounds: true` boards use `All complete` and complete-group wording and render `No complete round yet.` in `text-warn` (matching the four board notices) only when zero configurations exist and no run-in-progress, recalculation/mark, out-of-date, or refresh-error notice is active. A `full_rounds` board with zero configurations, group, dataset or model setup alike, draws no lineup, Export or card under any of those notices (`noRunGroup` in `analyze-board.tsx`, 2026-12-22).
- **A failed attempt changes only the failure figures.** The leaderboard samples graded
  attempts, so the board adds each complete configuration's errored attempts (the failed
  or void ones of the run scores' `ungraded` set; a failed job's scored sibling is no
  error and adds nothing) in that configuration's included runs (`row_runs` when `source.runs=True`, beside those launched again from another run, below; never compared when `source.runs=False`) and on the board-wide included complete-round task versions its row admits.
  Standard boards with known `executed_version` (Saved Standard Benchmarks and Standard Datasets) filter by board-wide included `(task_id, version)` pairs, while Legacy Standard Benchmarks (`custom_benchmark_leaderboard.py`, which drops `executed_version`) preserve versionless `(task_id, None)` admission without widening Model windows.
  On a model setup's board each model group's range is its own saved window, so a complete group's error on a version its window admits counts once any complete group sampled that version, though none of its own samples did (2026-11-02).
  On Dataset scopes (`source.runs=False`), `_failed_attempts` numbers ordinals over every ungraded attempt (unscored rows included) in `numbered_stored_trials(source.scope, ungraded=True)` before admission, then filters by joint `(config_digest, task_id, Task.version)` triples (and `(config_digest, task_id)` pairs for versionless entries) admitted by a complete owner of that digest via `in_arrays`, before `eligible_round_trials` picks the highest family-version (`numbered.c.task_version`) representative per `(config_digest, round_pool, task_id, ordinal)` and the outer query filters `outcome_class IN ('failed', 'void')`.
  Admission uses the executed `Task.version` (matching Dataset evidence and model windows), while representative ranking uses the family version (so a returned fork ranks at its parent's version).
  **Shared-digest disjoint-window boundary:** two complete groups sharing one `config_digest` with disjoint version windows still share one representative per digest ordinal (matching the graded leaderboard), so a group that completes on the newer version takes that ordinal from its sibling.
  **Same-pool unpositioned boundary:** because `trial_outcomes.ungraded` carries no round identity and `trials` carries no attempt-slot column, a late partial-round failed or void attempt sharing the exact same `round_pool` (a multi-attempt Benchmark `RunGroup` or Dataset `'community'` pool), `config_digest`, and already-sampled admitted `(task_id, version)` remains unpositioned and counts in `outcomes`, `meta["trial_ids"]`, and `analyze_board_trials`.
  A failed attempt whose `fclass` is `agent` also counts in `agent_failure`, including the board's Sectors `agent_failure` cells (`analyze_sectors.KEYS`); a void, grading or system failure counts in `outcomes` only.
  None counts in reward, cost, tokens, wall time, reward Sectors cells, or the public `measures`, `bytask`, and sectors parts (which read reward cells and `MEASURED` only).
  Only a failed attempt takes a failure
  class, so a scored attempt in a job with a reason stays plain
  scored. The first rule that matches decides, on every lane (`class_of_failure`, STA-1222, STA-1512):
  1. `system` when the payer rule (`payer.failure_class`) names the job's reason the
     platform's, whatever phase the attempt recorded.
  2. `grader` when the job is a regrade (`retry_of_trial_id`), which runs no agent, or the
     attempt recorded phase `verifier`.
  3. `system` when its code says the task's image never came up (`IMAGE_FAILURES`:
     `task_image_build_failed`, `task_image_build_setup_failed`,
     `environment_image_unavailable`).
  4. `system`, even after output began, when the exception recorded for the agent names a cause
     outside it. For the codes `agent_environment_error` and `provider_unavailable`,
     `recorded_exception` reads the exception's kind and the failed command's exit code back from the
     start of the stored message, where `exception_detail` wrote them. The kind is the platform's
     (`error_policy.platform_ended`) when it is `OSError`, or when Harbor's error table has a row for it,
     that row's reward does not count, and it is not one of `UNTOLD_CAUSE_TYPES`. Exit code 127, a
     command the shell could not find, is the platform's under any kind.
  5. `system` when the agent wrote nothing (`agent_wrote_nothing`): `trials.n_output_tokens`
     is exactly 0, or it is null and neither the trial nor any step records an agent start.
  6. `agent` for the rest, an attempt whose agent started with no output count recorded and
     one with no reason or record included.

  Rule 4 matches no error text: which text means which kind is Harbor's `ERROR_PATTERNS`. A time,
  context or output limit and a refusal stay `agent`, since their rows count the reward. So do the
  `UNTOLD_CAUSE_TYPES`: a plain non-zero exit, an unknown provider error, a request the provider
  refused, and the two memory limits. A usage limit or cut stream that Harbor recorded as a plain exit
  therefore still reads `agent` (5 of RandomBench's 34 on 2026-12-23). On pin `c3ed93c3`
  (harbor-patches#153, STA-1519), new Codex and Antigravity stream disconnects record
  `ApiConnectionClosedError` and Claude weekly or 5-hour limits record `ApiUsageLimitError`, which
  rule 4 classifies as `system`, while trials stored on earlier pins keep their recorded exception kind.
  Rule 5 reads no exception name, so a
  harness that crashes before its first token is `system` too.
  Export CSV classes each trial it reads with the same function (`observability._project_trial`, STA-1228),
  but counts an `agent` failure as reward 0 ([export statistics](../strategy/ge-analyze-implementation.md)).
  The payer rule itself is unchanged, so no charge moves. An `agent` failure counts in the outcome
  breakdown and the agent failure rate; a void, unscored, grading-failed or platform-failed
  attempt shows in the outcome breakdown only, a grading failure as Failed (grading). Reward, cost, tokens, time and criteria come from scored attempts, as the
  leaderboard's usage does.
- **A failed attempt launched again as a new run counts in the retry cost and in Trial outcomes (STA-1518).**
  `analyze_relaunches.launched_again` is the one rule. An errored attempt was launched again when a run
  the configuration counts has the same task family and the same launcher (`submitted_by`), is in another
  run group (another job, outside one), and started at or after the moment the failed attempt ended. The
  failure must also have run a task version (`trial_outcomes.task_version`) some counted run of the board used, which
  a legacy group's versionless rows do not check themselves. A
  regrade ran no agent, an attempt with no end time has no order, and one whose launcher's account was
  deleted names nobody, so none of them qualifies. Each such
  attempt is named in `relaunched`, and `RETRIED` adds its spend, whoever caused the failure. The cost
  therefore includes attempts lost to grading and account trouble.
  On a custom benchmark's boards, Standard and model setups alike, `_add_attempts` also takes such an
  attempt from a run the configuration counts nothing of, and it then counts in `outcomes` and
  `agent_failure` as any errored attempt does. An attempt nobody launched again stays out from there. A
  dataset board already covers every run of its pool, so it only gains the names and their cost.
  Two limits keep a run out of a board. `BoardSource.admitted_runs` holds the runs a Standard group's saved
  run list and partition admit (`group_page`; on the legacy group, the runs it resolved), so a run off the
  list or in a sibling partition adds nothing; a model setup has neither. And `as_open` leaves out a run group in another organization than the
  counted run's, or one closed in a way the counted one is not, since the board is refused whole to a
  viewer who cannot read all of it (below). `run_access` reads the ways, only for the run groups in
  question: owner-only, private (owner-only or a draft), awaiting security review, and not open to its organization (`open_group`).
  On a live public benchmark every account reads each run that is neither private nor awaiting review
  (`shared_group`), so there `run_access` drops the organization and `open_group`, and the other three still
  apply. A run group deleted during the build has no row there, so it stays out, and so does a failure that
  only a deleted run followed.
  A regrade that failed or was void leaves `OUTCOMES` on every lane; one that scored stays.
- **An attempt a retry replaced changes only the failure figures too (STA-1226).** The rounds
  leave it out, so `_add_attempts` adds it after the errored attempts, on every lane, for custom
  benchmarks, datasets and model setups alike. `agent_receipts.replaced_attempts` starts from the
  runs of the trials the row already counts, keeps the runs whose job succeeded and is no regrade
  (`replaces_its_ancestors`), and walks each one's retries back (`_retry_lineage`, the walk the
  receipts use). It takes an earlier job's trial when all of these hold: the same task version and
  the same `evaluation_config_digest`; a Harbor run that succeeded or failed, is not purged and is
  no regrade; a stored outcome; and `BoardSource.counted`, the clause that says what the board's
  builder may count. Each counts once per run group, under the counted trial's run and its own job,
  by its own outcome, whoever regraded it later. It adds to `outcomes`, and to `agent_failure` when
  its class is `agent` or when it was scored. A run whose retries all failed replaces nothing: its
  attempts stay as the errored attempts above hold them.
  Its `trial_outcomes` row is neither `eligible` nor `ungraded`, and that is what keeps a scored one
  out of everything else: the reward and measure cells, the task field, tool names, retried spend and
  invented claims ask for `eligible`, and regrade counts and New trials ask `held_by_a_round`.
  On production (read-only, 2026-12-22) this adds 177 attempts on RandomBench (172 failed, 3 void, 2
  scored) and 12 failed ones on one other board, and none on the other 12.
- **A viewer who cannot read every covered trial, or whose leaderboard hides a covered
  run, is refused the board (404).** These are the existing trial-set rule
  (`authorize_trial_set`) and the leaderboard's run rule (`visible_run_scope`: no other
  user's owner-only run), applied to the board's ids. The judge pairing is served only to a
  viewer who passes them over its ids as well, on custom benchmarks and public datasets alike
  (STA-1296). Otherwise Two graders side by side, Agreement and Case by case are absent, as they are when no
  case has two graders (`_store_judge` then stores no row), and nothing says that one was left out.
  The run rule matters for a run with one private job, whose other jobs' trials stay
  readable.
- **pass@k is left out where nothing reran.** It needs a run group that reran every task; on a
  board with none (every RandomBench model group ran each task once, 2026-11-02) the card would
  only say so, and where one did, a lineup run group with no rate at the k picked is named under
  the bars. Every lane's boards alike.
- **A model setup's board shows no judge pairing.** The pairing is built per
  configuration over all its runs, and model groups of one model share a configuration.
  It would land on one of those groups arbitrarily and cover runs the group's rules leave
  out, so `_checked_setup` returns none, on benchmark and dataset setups alike.
- **A covered task the viewer cannot see is named "hidden task N", with no org.** Its
  `org/name` key and name become the alias wherever the board names them, and its case
  becomes "hidden case N" in the tasks' `case` fields only, since a case is any author's
  string; another org's visible task of the same name keeps its name. Each hidden family
  and each hidden case gets one number, whatever versions the board combines, so the
  count of hidden versions stays hidden. Its values still count. The trial-set read gives no
  stand-in: `indexed_snapshot` leaves such a task out of its `tasks` map, while each of its trial
  rows still carries `task_name` and `trial_name` (`trial_read` clears neither).
- **A live published benchmark names its own history.** Since STA-1039 (2026-12-21)
  `_hidden_tasks` (`analyze_stats.py`) gives no alias to a covered task for which
  `public_history(benchmark_id)` in `visibility.py` holds: `Task.case_key IS NULL`, `~unapproved_origin(Task.task_id)`
  and `superseded_version(benchmark_id, public=True)` (`visibility.py`). The last is an EXISTS over
  that benchmark's `custom_benchmark_tasks` row joined to `custom_benchmarks` under
  `public_benchmark()` (published, not archived, not deleting), whose held task has
  `digest = task_digest`, the same `org` and `name`, a higher `version`, and no
  `unapproved_origin`.
  - The benchmark may be a column of an outer query. `superseded_version` then compares with that
    row and never lists its table again, which would match any benchmark's row (STA-881, 2026-12-30).
  - The id is passed by `read_group_stats` (through `_served`), by `zero_readable_boards` for
    rows with a benchmark, and by `board_keys.public_answers`. `read_dataset_stats` and dataset
    rows pass none, so dataset boards keep the rule above.
  - Aliases are keyed by `org/name` (`names.setdefault`), and `TASKS` (`analyze_queries.py`) gives
    one key per family, so a history version is named only while no other covered version of its
    family is aliased.
  - `drain_public_asks` (`board_keys.py`) registers a board's new `board_inputs` ids and asks
    again before it answers, so a grant is written only after its watches are registered. Since
    revision `1034a9c2e4f1` ([ADR-0125](../adrs/adr-0125-authorized-analyze-board-grants.md)),
    the same pass calls `authorized_analyze_grants.py` for custom boards without a public grant.
    Standard and Model groups use the first available grant in priority order (active owner,
    admin, direct View or Edit share, then shared organization). The last two use the trials,
    runs, task names, grades and reports available to that audience. Removing a share or
    membership drops that reader's access through it at commit. On startup the worker queues
    boards missing an admin, share or organization outcome under ADR-0125.
    Each pass that read an ask logs `public Analyze pass ms=<n>
    stored=<n> dropped=<n> put_off=<n>` (STA-1542): its time, the boards it stored across
    `public_analyze_boards` and `analyze_board_grants`, those it threw away because a loss of
    access, archive, or rebuild moved the board's `access` meanwhile, and the boards put off for
    an unwatched input. Pass five (`settle_public_analyze`) routes `archived_at`-only updates
    through `public_analyze_archives` so `public_analyze_boards`, `public_analyze_states`,
    `org_member:*` grants and waits on the archived benchmark, and cross-benchmark watchers
    withdraw. Its `user:*`, `bench:*` and `audience:evidence` grants survive archive alone.
    Setting `deletion_started_at` withdraws all rows and discovery skips
    `deletion_started_at IS NOT NULL`. A newer score change throws nothing away. New trials that keep arriving still put a
    board off, pass after pass, and its page then stays on "Building this board". Once its write
    commits it logs `public Analyze grants added boards=<n>`, the boards it granted that held no
    grant when it wrote, a first grant included. The line gives no time since the withdrawal,
    which nothing stores. The member branch of `board_inputs` covers Model setups' boards too,
    and watches `md5('user/' || owner_id)::uuid`, per-share `md5('bench_share/' || ...)`, and
    `organization_id` only for non-public boards or live public boards holding
    `public_analyze_states(waiting=false)` or authorized grant/state rows. Since revision
    `1034d4a7c8b2` (`STA-1034-G4`), pass five also captures `analyze_dataset_stats`,
    `analyze_dataset_judge_stats`, and `analyze_dataset_model_stats` as rebuilds, scopes
    `pa_leaderboard_groups` per dataset group (`md5(dataset_id || '/' || group_id)`) plus
    `dataset_auto` for public groups, withdraws on `canonical_dataset_publications` delete and
    `canonical_dataset_tasks` delete (`dataset_auto`), and extends `board_inputs`, `_versions`,
    `_SEED_MISSING_ASKS`, and `authorized_answers` to write `owner_kind = 'dataset'` rows:
    `audience:evidence` (priority 2) + `audience:signed_in` (priority 5) for public/automatic
    dataset groups and setups, and `user:<creator>` (priority 1, active users only) for custom
    dataset groups and setups (enforcing `viewer_sees_every_task` on `AnalyzeDatasetModelStats`).
  - Migration `20261217_public_analyze_status` captures `custom_benchmarks`,
    `custom_benchmark_tasks` and the compared `tasks` fields with withdrawal: a change to an id a
    board watches deletes its grant at commit and asks again. Since revision `7fccea373e13`
    (`20261221_public_analyze_case_capture`) the `tasks` comparison includes `case_key`. Before it,
    a case-only change asked again only through the family's new `score_refresh_queue` row, a
    status input, and the grant stayed until the worker's next answer (scratch PostgreSQL 18,
    2026-12-21).
- **The field statistics compare one set of run groups on the tasks they all share.**
  Omnibus tests, the Holm family, rank intervals and tiers, task discrimination, and the
  field's bands and medians run over the compared set (`compared_set` in `analyze_statistics.py`),
  which since STA-867 (2026-12-15) returns the complete run groups only over the tasks every one
  of them has a reward on, with no leading-by-coverage fallback.
  On legacy stored boards without `full_rounds` (built before STA-867), `compared_set` fell back
  when fewer than three complete groups existed to the leading run groups by coverage maximizing
  `configs * shared_tasks` (at least two shared tasks), and on production (read-only, 2026-11-01)
  RandomBench compared three incomplete groups on 224 of 253 tasks.
  A task some of them did not run is left out of those statistics, except that a measure's
  task and metric fields also read any task every compared run group recorded it on (`RECORDED`
  in `analyze_queries.py`, 2026-11-02, both board kinds), so a task some of them only failed keeps
  those failures in the failure field while its reward field leaves it out. Migration
  `e4a9c7d21f58` marked historical Standard boards whose compared set held an incomplete run
  group (2 of 15 on production, read-only, 2026-11-02). A pair inside the
  set is tested on its shared tasks too, so its Holm-adjusted row and its win counts read the
  omnibus's sample; a pair outside the set keeps every task the two share. "Complete" keeps its
  leaderboard meaning (hollow marks, the "All complete" preset); "Top 3 by reward" picks from the
  compared set. The cards these
  statistics feed open with "Over N run groups on M shared tasks"; the difficulty card plots each
  task's field mean on that set against its discrimination (2026-11-03; it no longer plots Rasch
  difficulty). The frontier cards rank run groups on the tasks they share (below).
  This applies to every lane alike.
- **A task shows its name; where two orgs' tasks share one, it shows `org/name`.** The
  board lists every task the stored task list holds, complete configuration or not, and
  the "By task" task select lists every task some group in scope has a value for; the field's
  median and range come from the compared set's shared tasks, so a task outside it, a measure the
  set did not record there (as RandomBench's read_edit_ratio on 6 shared tasks), or a group with no
  compared set gets bars whose hover names no field.
- **The half rule: a run group's figure is drawn only when it covers at least half of what that run
  group was scored on (2026-12-22, STA-1218).** This bullet is its one full statement in the notes; other
  passages name it. Exactly half counts, and with nothing scored nothing is drawn. No benchmark, grader or
  measure is named in it. RandomBench drew precision for all 16 model groups at 0.67 from 3 of their 362 tasks.
  - **What a figure is judged against.** A stored measure and a round's usage: the run group's scored tasks
    (`configurations[].tasks`). A sector term: the tasks that run group was scored on in the term (its reward
    cell's `n_tasks`). An invented-claim rate and a Tools called column: its scored attempts. On the public
    page: the `measures` part's `scored`, or the picked term's own. Export's `_round_` columns: the tasks with
    a counted run, or for a pair the shared ones ([GE Analyze](../strategy/ge-analyze-implementation.md)).
  - **Where it lives.** `coversHalf` in `board-model.ts`, applied by `Model.row` and `Model.round`, while
    `Model.stored` reads a figure whatever it covers, and by Export's statistics (`analysis-stats.ts`); its copy in
    `landing/src/lib/public-benchmark/analysis-more.ts`; and `_covers_half` in `analyze_stats.py`, which the
    build applies to the frontier cards and Cost per 0.1 reward.
  - **A measure no run group passes on** leaves the picker of the precision card, Time to first token by
    configuration, Failure signals, Ranked, Per round, Retries and relaunches per round and What the
    benchmark is made of,
    which list it under "recorded on under half of the tasks" with its best count ("Read:edit ratio (10 of
    166 tasks)"). A measure that also holds one value everywhere is listed there alone. A card left with
    no measure but such ones is hidden.
  - **Where only some run groups fall short,** their bars, or their Tools called columns, go, and those in the
    lineup are named with their counts. Where the time goes drops only the part that falls short and gives its
    count; a grading time that falls short goes from the end of its bar with no note. A lineup of such run
    groups alone says the measure was recorded on under half of what they were scored on, not that nothing was
    recorded.
  - **On the public page** a group that falls short has no bar, and a measure no group passes on says no
    model has it yet. Under All, Cost, its other token totals and Score per $100 read their figures from the
    `leaderboard` part and their task counts from the `measures` part's `rounds`, joined by model, harness and
    reasoning. Under a term every tile but By task takes its count from the `analysis` part the same way. A row
    with no count there keeps its bar, and so does one whose identity either part repeats, as two providers of
    one model do (`countsBeside`): a run holds `measures` and `analysis` while the `leaderboard` part is
    rebuilt, so two such groups can be in another order. The leaderboard itself prints every total.
  - **Exempt: By task,** which shows one task's own mean, with the measure's other tasks one pick away.
  - **On a sector** (What the benchmark is made of, both Ranked cards and Time to first token by configuration) a figure is
    judged against the run group's reward cell on that term (`cellCovers`), worked-out figures as stored ones.
  - The reward, pass, rank and pairwise figures rest on the scored tasks themselves.
  - This applies to every lane, harness and board kind alike.
- **A ranking gives no chip to a sector with a value missing (STA-1506).** Where the build stores no sector cells of a measure,
  `foldedAxis` works out a term only when every run group has as many reward values over the term's tasks as its stored reward
  cell there counts. It works out none of the measure's terms when a run group lacks more of its values than of its reward's,
  each against the group's stored count, since nothing then names the sector. So a term whose cells `_trim_hidden_sectors`
  dropped, or whose task values a reader is not sent, has no chip, never a figure over the rest. On RandomBench's board
  (2026-12-23, read over REST, 16 groups) the same working gave every one of the 2,688 stored cells its own count and value.
  This applies to every lane, harness and board kind alike.
- **One value is a figure, not a chart (2026-12-22, STA-1235).** Where a card would draw one bar or one dot (a board or lineup
  of one run group, one run group with a value, one candidate judge), it shows that value in large type with the run group's
  swatch and name and the hover card's other lines, the 95% interval and task counts among them (`Built.figure`,
  `board-ui.Figure`). The two frontier cards show reward beside cost or time. A run group's name is a button that adds it to the
  lineup or takes it out; a candidate judge's is plain text. Notes on run groups left out stay. Stacked bars, tables and rings are drawn as before, since they
  show several values. The public page does the same in its Analysis tile and See more (`oneFigure`), hidden from a screen
  reader, which reads the hidden table. This holds on every lane and board kind.
- **Where the order changes names only a tested change of leader (2026-12-22, STA-1235).** Each row gives the sector, its
  shared tasks, who leads it and Kendall tau. Place changes lists the places of the run groups in a `reversal`
  (every run group leading the sector ahead of every one leading overall), and the column is left out when no sector of the axis has one, as on RandomBench. The line above the table names the overall leader, or every
  run group tied for that lead (`balanced[].micro` within a billionth of the best, as `_leaders` counts a tie), each placed first overall, and says
  no sector's leader is ahead by more than chance when every row was tested and none is. The build tests no other place, so
  none is named: 10 to 16 of RandomBench's 16 model groups change place in each of its 26 ranked sectors. A board of one compared run group
  says it needs two, as Gap on shared tasks does. This holds on every lane.
- **A measure with one value everywhere is not offered.** Ranked, By task,
  Time to first token by configuration and Failure signals omit a measure from the picker
  when it has at least two cells and every measured trial across those cells has the same
  value. The board compares the lowest and highest trial values. Equal cell means alone
  leave the measure selectable, as does a single cell on By task. The same rule applies to a single
  model group across tasks. Since 2026-12-22 (STA-1235) Ranked, Time to first token by configuration and Failure signals
  also leave out a measure when two or more bars would be drawn and all print the same text (`alike`, on the text
  `uprightFormat` puts over a bar with room to spare, in the unit the bar draws: a percent for a Failure signals fraction), as RandomBench's
  models used, 1.000 to 1.039, prints 1.0 sixteen times. By task leaves one out when some task draws two or more bars and no
  task's bars print two values (`alikeByTask`, STA-1302). Both rules read the run groups drawn, all of them or the lineup, so a measure can
  leave or come back with the lineup; the picked measure is kept meanwhile (ADR-0052). One run group drawn is never alike.
  The card lists each omitted measure and its value, for By task the lowest and highest over all the tasks these groups have a value on when those two
  print differently, under
  "no difference between the run groups drawn, once rounded". If all measures are omitted, the card keeps its
  title and that list, and its All / Lineup switch when All would offer one. Failure signals says how many of all run groups
  record its measure. This applies to every lane alike.
- **A recorded zero cannot sit on a log axis**, so the log frontier scatters (`cost_frontier`,
  `time_frontier`) leave a `$0` or `0 s` run group off the axis and name it under the chart in
  its own unit ("$0, self-hosted" for cost, "0 s" for time); rankings and "By task" draw on a
  linear axis from 0, so their `$0` bar stands at zero. Each chart states its own reason; the
  card adds none.
- **A task with no discrimination is named under the discrimination card**,
  not dropped (saturated, scored alike by every compared group, or ranked against other tasks that
  do not vary); where every task is one,
  the card says no task discriminates. A discrimination bar that is not significant for the
  group count is drawn grey, never hidden, as are the difficulty dots.
- **Pairs and ranks say what they rest on (2026-11-03).** A paired test of equal non-zero
  differences shows "all differences equal" instead of a p and, on a board with `matched_intervals`, draws no
  interval, a gap on fewer than five tasks shows its
  n, a Rasch ability placed on fewer than five tasks shows "(n = k)" the same way, Trial outcomes counts attempts including those a retry or a new launch replaced, and
  Failure signals add the attempt-level agent-failure rate beside the task average, over the attempts the stored
  measure counts (void, grading and system failures left out, `analyze_queries.py`).
- **A fraction ranking starts at zero** unless a value drawn falls below it. On a ranking, a
  fraction or reward measure (registry unit `reward`) whose stored and drawn values all lie in
  0 to 1 has its interval drawn, printed and shown in the tooltip from 0 to 1 at most, since the
  mean of such values stays in that range. A Student t bound below 0 or above 1 is cut there;
  any other measure keeps its computed interval. The frontier's reward whisker and tooltip are
  held to 0–1 the same way.
- **Two judged configurations with one model and effort are labelled with their agent.**
  The judge chart pairs each criterion with the key's recall on that criterion's cases.
- **A value built from only some of its sources (`complete = false`) is left out.** The
  cell's trial count says how many trials were measured whole. The registry can store
  such values for the trace counts (tool calls, LLM calls, tool errors, reasoning and
  cache-write tokens), tool error rate, thinking share, truncated turns, models used,
  criterion pass fraction, summed agent time and output speed (output tokens over that
  agent time), in every lane.
- **Tool calls and MCP calls count the calls a script writes, not the times they ran.** Codex
  calls tools inside the scripts its `exec` tool runs. A call written once inside a loop runs
  once per item, so for such a script the count is a floor: 214 of 954 sampled scripts naming a
  tool hold a loop (production, 2026-12-22). MCP calls stayed unknown for Codex until STA-1232;
  it is shown now because Tools called already listed the same count per server, so the board
  gave the figure on one card and called it unknown on another. A server or tool named only in a
  branch the script did not take still counts. This holds in every lane.
- **A read trace that shows no MCP call counts as 0 in MCP calls and MCP servers used (STA-1306).**
  Tools called divides by every read trace, so the two cards average the same attempts, and both
  average each task first, then the tasks (STA-1307), so a task run more often weighs the same. An attempt
  whose trace was not read counts in neither. Codex names a server only in a script `exec` runs, so a
  trace without one counts as 0 when it called no tool, or only tools `TOOL_CLASSES` has a Codex row
  for. One that called any other name reports neither measure, because an older Codex called MCP tools
  under bare names (none of 5,146 read Codex traces on production, 2026-12-22). A harness whose trace
  does not show MCP calls, such as OpenCode, reports neither as well. Tools called still divides by
  those two kinds of trace, so a run group holding one would show a lower average there than in MCP
  calls; no stored board counted one on 2026-12-22. This holds in every lane.
- **A board that mixes harnesses does not rank its groups by reads (STA-1232).** Where the board's
  run groups run more than one harness, or one of them merges several and is labelled `Mixed (…)`
  (`mixesHarnesses` in `board-model.ts`), Ranked and By task leave out Read share, Search share,
  Run share and Read:edit ratio, and Tool mix keeps the lineup's order instead of sorting by Read
  share. Each harness reads files its own way, and a shell call cannot be told apart well enough
  to correct for it. In 281 sampled RandomBench traces (2026-12-22), 40 to 74% of shell lines ran
  a script, which may read, compute or both; and one counted read line held more than one program
  in 57% of Codex's, 80% of Claude Code's and 16% of Antigravity's. Edit and Other share, and a
  board with one harness, are unchanged. This applies to custom benchmark, public dataset and
  model setup boards in every lane.
- **The cost and time frontier cards rank run groups (or model groups) on the tasks every ranked one has
  both figures for** (STA-1223, 2026-12-22; `frontier_rows` in `analyze_stats.py`). Each card works on
  its own measure, cost or wall time, and follows the half rule: a run group with that measure on
  under half of its scored tasks is left out first. It gets no dot, and the list under the chart gives
  its count ("Not drawn: … (3 of 362 tasks)", or "(no value)" with none recorded). A group left off
  the cost card has no Cost per 0.1 reward bar either; when it is in the lineup, the line under that
  card names it with the same count. The ranked groups are the board's complete ones left, whatever
  the lineup. Their shared tasks are those where every one of them has a reward and the measure.
  When the shared tasks are at least half of the tasks the board holds any measure on (one with only
  agent failures counts), each ranked group's reward, interval and cost (mean) or time (median) come
  from them, and the dashed step joins the groups none beats there. Otherwise no group is ranked:
  each dot comes from the group's own tasks with both figures, and a note under the chart says "No
  frontier: the run groups share a cost on under half of the tasks." ("a waiting time" on the other
  card). Cost per 0.1 reward divides the cost card's own two figures. A dot's hover, and a Cost per
  0.1 reward bar's, give "Shared tasks" or "Own tasks" as "348 of 362". A row's own `reward`, `cost`
  and `wall` stay over all its tasks, which the lineup picker prints beside the leaderboard's, so a
  dot can differ from them: by up to 0.018 reward and 2.9% cost on RandomBench (2026-12-22). There,
  12 of 16 complete groups lacked a cost on 1 to 7 of 362 tasks and were on no cost frontier before;
  the 16 share 348. This holds in every lane, on Standard and Model groups, for custom benchmarks
  and public datasets.
- **A group short of a task is drawn and not ranked on those cards** (2026-11-06). It keeps its hollow dot, on its own
  tasks, and its hover card reads "no, covered N/M tasks"; it takes no task from the shared ones and knocks no
  complete group off the step (`frontier_rows` ranks the keys the build passes as `finished`). A chart with no
  complete group in scope has no step and says so under it ("No frontier yet: no complete run group
  to rank."; 2 of 15 stored boards on 2026-11-06). A ranked group the log axis cannot place, such as
  a self-hosted group's $0 cost, is listed under "Not drawn" beneath the chart, and a note says the frontier includes it,
  also when no scoped group is on the axis and the chart shows its empty state. A key under each frontier
  chart names the dashed step when it joins two or more groups (one point draws no line) and,
  when one is drawn, the hollow dot. The captions say no cheaper (or faster) complete group scores
  higher, since a hollow dot may sit above the step. This holds in every lane.
- **A task family whose scored versions name different cases (or some none) has no
  case**, so the judge pairing leaves it out. A version with only failed or void attempts
  adds no value to pair, so its case is not counted.
- **Per-configuration intervals on the charts are drawn only from five tasks up.**
  Below that, a tooltip says "too few tasks".
- **The board shows the group's current revision.** Choosing an older leaderboard
  revision does not change it.
- **Zero serves a board only to the viewers it is calculated for** (every signed-in
  viewer for public dataset groups and the dataset pairing, the creator for a custom
  dataset group, the owner alone for a custom benchmark) and never with an alias;
  every other reader sees the same board over REST. On every lane a change to who may
  read reaches Zero at the run pass or the board's next build (Delivery through Zero).
- **A public dataset shows no board until a group is saved.** Its Metrics tab says "No run
  group yet" and offers Create group; it reads no page or board meanwhile.
- **A dataset group is deleted from the group bar** (Delete group, then a confirm) by its
  creator, or by an admin for a public group; the page then falls back to the first group.
  A link naming a group the viewer cannot see (another user's custom group, or one deleted
  since) shows "The linked group is not available" and Show available groups instead.
  A custom benchmark saves its whole list and offers no delete.
- **A public group's board counts only the community pool**, the trials the public
  leaderboard reads, in every lane. A custom group's counts that pool plus its creator's own
  runs on the dataset, and only its creator can read it; another user's read is a 404.
- **A dataset group's run group pools one model, provider and effort** over every public
  round and harness version the group allows, as a custom group's row does, so it is not one
  public leaderboard row: that leaderboard lists a row per round and configuration.
- **A public group comparing a task no one may see is unavailable** and keeps no board, as a
  custom group with a hidden task is, until an admin edits it; the group list masks it.
- **The judge pairs public groups only**, so a creator's runs never reach a pairing other
  users read.
- **A dataset group combines task versions.** A dataset's pool is shared, not one per run, so
  the editor offers no "separate version sets" and the API refuses `separate`.
- **A dataset group with no stored board yet is a 404**, which the page shows as "no
  statistics stored", until the save's refresh or the next change stores one.
- **The per-run Metrics view is gone.** Metrics draws the stored board on both kinds; a
  public dataset's runs are picked and analysed on SE Analyze.
- **Refused placeholders are suppressed.** `keepSameBoard` (`analyze-board.tsx`), the
  Analyze board's `kept` state, and the Analyze report placeholder lookup
  (`benchmark-analyze.tsx`) clear or suppress cached data on any `401`/`403`/`404`
  refusal (persisted across subsequent `503` retries via `observeQueryCacheRefusals`,
  `isQueryAccessRefused`, and `isQueryScopeAccessRefused`, and checked on both the
  status and REST queries before rendering) so refused boards or older pick reports
  never render across source, calculation-time, retry, or pick changes. The Model
  rows (`benchmark-analyze.tsx`) and the issue list (`analyze-issues.tsx`) hide on their
  own read's refusal too (2026-12-07, STA-417). The refusal itself stays shown while the
  board is asked again (Reading a board, STA-932).
