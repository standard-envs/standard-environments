---
type: adr
title: "ADR-0053: Withdraw stored dataset rounds in the write transaction and fence concurrent rebuilds"
description: "Stored dataset rounds carry a commit-maintained publication gate (`published`, `withdrawal_seq`, `gap_task_ids`, `complete_round_count`, `scores_updating`, `scores_stale`) settled once per transaction by deferred SQL triggers so revoked evidence or hidden gap tasks withdraw in the writer's own commit, wake settled REST tabs via `pg_notify`, and fence any in-flight rebuild without timers, polling, caps, or in-memory state; part B publishes each row's REST-serialized `public_row` over signed-in Zero by a random `row_id`, never its `payload` or `config_digest` column."
resource: "services/api/src/ge_api/services/stored_dataset_round_withdrawal.py"
tags: [adr, datasets, leaderboard, postgres, triggers, zero]
status: stable
timestamp: "2026-12-16"
sources:
  - "services/api/src/ge_api/services/stored_dataset_round_withdrawal.py"
  - "services/api/src/ge_api/services/stored_dataset_rounds.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/services/score_projection.py"
  - "services/api/migrations/versions/20261216_stored_dataset_round_withdrawal.py"
  - "services/api/migrations/versions/20261216_stored_dataset_round_public_rows.py"
  - "services/api/migrations/versions/20261230_stored_dataset_task_modes.py"
  - "services/zero/src/schema.ts"
  - "services/zero/src/queries.ts"
  - "services/api/src/ge_api/services/completed_rounds.py"
  - "services/api/src/ge_api/services/effective_effort.py"
  - "services/api/src/ge_api/services/campaign_follow_asks.py"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/live-events.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-869"
  - "https://linear.app/standard-environments/issue/STA-1018"
  - "https://linear.app/standard-environments/issue/STA-1019"
  - "https://linear.app/standard-environments/issue/STA-1287"
  - "https://linear.app/standard-environments/issue/STA-1537"
  - "https://linear.app/standard-environments/issue/STA-1949"
---

# ADR-0053: Withdraw stored dataset rounds in the write transaction and fence concurrent rebuilds

[STA-869](https://linear.app/standard-environments/issue/STA-869) /
[STA-1018](https://linear.app/standard-environments/issue/STA-1018): stored dataset rounds relied
on request-time SQL checks (`_dependencies_revoked_expr`, `public_missing_where`) while writers
emitted servable `DATA` marks through `score_projection`. A failed projection savepoint committed
with no mark, job-scoped privacy or draft flips returned `False` from `_removes()`, settled REST
tabs received no wake on withdrawal, and a concurrent `_rebuild_rounds_header` could store over a
revocation—including a trial's first inclusion.

## Decision

1. **Header publication gate and fence columns (`stored_dataset_rounds`).** Add `published`,
   `complete_round_count`, `scores_updating`, and `scores_stale` (safe for later Zero
   publication) plus internal `gap_task_ids` (distinct pinned tasks exposed in stored
   `missing_ordinals`) and `withdrawal_seq` (monotonic concurrency fence). Add
   `completed_rounds.latest_analysis_id` maintained in-commit by `WHEN`-limited triggers on
   `analyses` for ready non-owner-only round analyses, serialized in
   `refresh_completed_round_latest_analysis` via `PERFORM 1 FROM completed_rounds WHERE round_id =
   p_round_id FOR NO KEY UPDATE` (compatible with the `analyses.round_id` FK `FOR KEY SHARE` lock,
   preventing FK-upgrade deadlocks while ensuring a fresh `READ COMMITTED` snapshot before
   selecting the latest analysis; cross-round `round_id` updates lock in `LEAST`/`GREATEST` order).
2. **Narrowing/flag triggers and one set-based deferred commit pass.**
   `UPDATE OF`/`WHEN`-filtered triggers on hot tables (`tasks`, `job_submissions`, `trials`,
   `analyze_board_parts`, `score_refresh_queue` `failed_at`) plus event-scoped triggers on
   `task_run_returns` (`UPDATE`/`DELETE`), `draft_revision_runs` (`INSERT`/`UPDATE OF job_id`),
   `canonical_dataset_tasks` (`INSERT`/`UPDATE`/`DELETE`), and `score_refresh_queue`
   (`INSERT`/`DELETE`, queuing one representative task per family via `ORDER BY version DESC LIMIT
   1`) are installed as `DEFERRABLE INITIALLY DEFERRED` constraint triggers (`zz_sdr_*`) that queue
   compact `(txid, source, id)` rows into `stored_dataset_rounds_pending` during commit wave 1
   (taking zero locks on `stored_dataset_rounds` or stored-page tables). Because each wave-1 insert
   into `stored_dataset_rounds_pending` appends `stored_dataset_rounds_settle` to commit wave 2,
   every legacy `stored_page_flags` and `stored_page_mark_flag_*` trigger across the entire
   transaction completes before `settle_stored_dataset_rounds()` acquires any `stored_dataset_rounds`
   lock, eliminating cross-table lock-order cycles. Application writers never issue
   `SET CONSTRAINTS ALL IMMEDIATE`—dataset publication (`harbor_dataset_publish.py`) sets only its
   nine named `trg_canonical_*` validators immediate (then restores them deferred) and analysis
   deletion (`analysis_deletion.py`) names only `fk_analyses_previous_analysis_id`—keeping
   `zz_sdr_*`, `stored_dataset_rounds_settle`, and later passes in the four-pass shared settle order
   ([ADR-0054](adr-0054-deferred-settlement-lock-order.md)). One `DEFERRABLE INITIALLY DEFERRED`
   constraint
   trigger (`settle_stored_dataset_rounds()`) then drains
   the transaction's pending rows in one set-based pass, expands affected datasets across both
   withdrawals and score/mark flags, locks every affected `stored_dataset_rounds` row once in
   `ORDER BY dataset_id FOR UPDATE`, never writes `analyze_board_parts`, increments
   `withdrawal_seq`, flips `published = false` whenever a direct dataset/definition change
   occurred, any trial in `trial_ids` fails public readability (`r.job_id IS NOT NULL`, unpurged,
   non-private, non-draft, public/returned-fork task, preserving the `root_of_kept_regrade`
   exception), or any task in `gap_task_ids` ceased to be public, and refreshes `scores_updating` /
   `scores_stale` using public tasks only. Legacy `refresh_stored_page_flags()` and
   `refresh_stored_page_mark_flag()` remain untouched for the four stored-page tables.
   Alphabetical trigger-order pairs (`zz_sdr_*` after existing triggers on the same table and
   event):
   - `tasks` (`UPDATE`): `score_refresh_update` -> `zz_sdr_withdraw_tasks_update`,
     `zz_sdr_widen_tasks_flags`; (`DELETE`): `score_refresh_delete` ->
     `zz_sdr_withdraw_tasks_delete`.
   - `job_submissions` (`UPDATE`): `score_refresh_update` -> `zz_sdr_withdraw_jobs_update`;
     (`DELETE`): `score_refresh_delete` -> `zz_sdr_withdraw_jobs_delete`.
   - `trials` (`UPDATE`): `score_refresh_update` -> `zz_sdr_withdraw_trials_update`; (`DELETE`):
     `score_refresh_delete` -> `zz_sdr_withdraw_trials_delete`.
   - `task_run_returns` (`UPDATE`/`DELETE`): `score_refresh_update`, `score_refresh_delete` ->
     `zz_sdr_withdraw_task_run_returns`.
   - `draft_revision_runs` (`INSERT`/`UPDATE`): `score_refresh_insert`, `score_refresh_update` ->
     `zz_sdr_withdraw_draft_revision_runs`.
   - `canonical_dataset_tasks` (`INSERT`/`UPDATE`/`DELETE`): `score_refresh_insert`,
     `score_refresh_update`, `score_refresh_delete` -> `zz_sdr_withdraw_canonical_dataset_tasks`.
   - `score_refresh_queue` (`INSERT`/`DELETE`/`UPDATE OF failed_at`): `stored_page_flags` ->
     `zz_sdr_flag_score_queue_write`, `zz_sdr_flag_score_queue_failed`.
   - `analyze_board_parts` (`INSERT`): `stored_page_mark_flag_insert` ->
     `zz_sdr_flag_board_mark_insert`, `zz_sdr_withdraw_definition_mark_insert`; (`DELETE`):
     `stored_page_mark_flag_delete` -> `zz_sdr_flag_board_mark_delete`.
3. **Rebuild fencing, unmarked recovery, and post-settlement flag parity.**
   `_rebuild_rounds_header` reads `withdrawal_seq` before calling `dataset_rounds_for_store` and
   checks it inside `Computed.fresh` after locking the dataset, the board's mark row and the
   header (`_lock_rounds` -> `_lock_header`). If `withdrawal_seq` moved, the rebuild skips storing
   and returns `RebuildPass(again=True)`. `_replace_rows` writes `scores_updating = updating or bool(marks)`
   without predicting mark clearance; if `clear_mark` subsequently deletes the mark,
   `zz_sdr_flag_board_mark_delete` clears `scores_updating` in the same commit, whereas if
   `clear_mark` converts a `DATA`/`DEFINITION` mark with nonempty `changes` into a `SCORE` mark
   (or `hold_mark` holds it), `scores_updating` stays `true`. `marked_owners(owed=True)`,
   `_rebuild_rounds_header`, and `_backfill_dataset_headers` also recover any `published = false`
   header even when no `analyze_board_parts` mark exists. `score_projection._removes()` also
   treats a changed job as a removal when it holds a trial and is private, owner-only or linked
   to a draft, or when its last trial went. Changed 2026-12-24 (STA-1533): a job that never
   showed a trial, such as a launch, is no longer one, since it has nothing to withdraw.
   Since STA-1537 (2026-12-24) a drain of metric re-reads leaves a published header unmarked when
   it moved nothing the rounds are built from. `withdrawal_seq` does not move when a trial is made
   public, so it does not fence that skip: `_settled_headers` skips no header that is marked or
   lacks an eligible trial of the re-read jobs. The [rounds header checks](../architectures/analyze-board.md)
   also keep a refresh when a roster or step score could have changed, including deletions.
4. **Live wake, backfill parity, and REST defense-in-depth.** `AFTER UPDATE OF published ON
   stored_dataset_rounds` fires `pg_notify('ge_live_changes', 'leaderboard:' || NEW.dataset_id)`
   when `OLD.published IS DISTINCT FROM NEW.published`. The migration backfill sets `published =
   false` if any stored incomplete row's `missing_ordinals` points to a non-public or missing
   canonical task, in addition to definition marks and revoked `trial_ids`. REST
   `stored_dataset_leaderboard` answers `building=True` immediately when `published` is false
   while keeping `_dependencies_revoked_expr()` (with `Trial.job_id IS NOT NULL`) as a logged
   defense-in-depth parity check; signed-out REST behavior is unchanged.

5. **Part B: signed-in Zero reads the stored rounds
   ([STA-1019](https://linear.app/standard-environments/issue/STA-1019)).** Zero publishes the
   header's `dataset_id`, `published`, `public_rows`, `stored_at`, `task_count`,
   `complete_round_count`, `scores_updating`, `scores_stale` and `task_modes`; each row's `row_id`, `dataset_id`,
   `complete`, `score`, `completed_at`, `covered_tasks`, `round_number`, `tie_rank`, `round_id`,
   `has_public_gap`, `missing_ordinals` and `public_row`; and `completed_rounds.round_id` and
   `latest_analysis_id`. It never publishes a row's `payload` column (the raw evaluation config,
   judges with their routes, credential sources and contributor user ids), nor its `config_digest`
   (taken over argument text a guessed list could be checked against) and `round_pool` columns.
   - `public_row` is REST's own row (`round_row` or `progress_read`, through `public_round`) less
     what REST fills in when read: `contributors`, `round_id`, `latest_analysis_id`,
     `missing_tasks`, `missing_task_total`, `missing_task_limit` and `missing_task_offset`. It adds
     `contributor_shares`, with a user id only on a credited share, for `people.names` to name. An
     incomplete row keeps the judge `credential_source`/`credential_provider` labels and the single
     shared `credential_source` that REST's progress shows, since `incomplete_offset` already pages
     every incomplete round to every reader. It also keeps REST's `configuration.digest` and
     `round_key` (digest, pool, number): the stored `config_digest` without `model_load_settings`,
     else the public digest, since contributors add runs to that key (STA-1019 ruling 4). A
     complete row carries only the public digest; the two columns stay unpublished.
   - `row_id` is a random uuid and the replica identity
     (`REPLICA IDENTITY USING INDEX uq_stored_dataset_round_rows_row_id`): PostgreSQL replicates an
     update or delete only when the column list covers the replica identity, and the primary key
     holds the digest. `_replace_rows` upserts on the primary key, writes a row only when a value
     moved and deletes rows the build lacks, so a kept round keeps its `row_id`.
   - `tie_rank` is a row's place in REST's own order (`complete_round_order`,
     `incomplete_round_order`) among rows tied on the order's visible keys (complete: `score`,
     `completed_at`; incomplete: `covered_tasks`, `round_number`, `completed_at`), so Zero orders
     by those keys and `tie_rank` as REST orders by the digest.
   - `has_public_gap` is generated as `missing_ordinals IS NOT NULL`. While `published` holds, §2
     keeps every gap task public, so it equals REST's `_has_public_missing_task`, and
     `datasets.rounds` sends exactly the incomplete rows REST pages.
   - **Recovery predicate.** A header is owed when `published = false OR public_rows = false`.
     `_replace_rows` sets `public_rows = true` in the commit that writes every row's `public_row`,
     and the migration leaves every existing header `false`. The start pass's
     `marked_owners(owed=True)` and `_rebuild_rounds_header` rebuild each such header once with no
     mark, so REST shows no updating banner meanwhile. `_backfill_dataset_headers` keeps its
     `published = false` predicate, because it marks with `DATA`.
   - **Declared modes ([STA-1949](https://linear.app/standard-environments/issue/STA-1949),
     2026-12-30).** `task_modes` holds the workflow modes (`single`, `team`, `multi_step`) that the
     dataset's public tasks declare, which no round shows before the first one of that mode.
     `_replace_rows` sets it with the rows. `refresh_task_modes` locks and updates only headers whose
     modes moved: `_backfill_dataset_headers` runs it for every built header in a transaction after
     its marking one, and `_rebuild_rounds_header` runs it for its dataset when there is no mark and
     nothing to publish. A bundle re-index, the runtime backfill or a run-group submit that changes a
     task's team tag or explicit steps takes no header lock, since its commit-time settle could take
     headers in the opposite order; `ask_task_modes` asks for the rebuild of each dataset holding the
     task. Null means not filled yet.
   - `datasets.rounds` reads a header only while `published AND public_rows`; with no header the web
     reads REST. `canonicalBenchmarks.membersByOrdinals` gives the members at the asked ordinals
     whose task the viewer holds a key to.

## Consequences

- Zero post-commit exposure window across concurrent rebuilds, failed projections, and raw SQL
  writes, with no timers, polling, caps, or cross-request in-memory state.
- A score commit and a rounds rebuild both take the header board's mark row before the header, so
  they do not deadlock on those two rows. The rebuild takes the mark in `_lock_rounds`. The score
  marks the board, then reaches the header at commit, in `settle_stored_dataset_rounds()`, which
  locks only `stored_dataset_rounds` in `ORDER BY dataset_id FOR UPDATE` and never locks or writes
  `analyze_board_parts`. The score also holds the publication row, `FOR NO KEY UPDATE`, which the
  rebuild's foreign-key check (`FOR KEY SHARE`) passes.
- This ADR first said the settle function alone made the two deadlock-free. It did not. Until
  [STA-1287](https://linear.app/standard-environments/issue/STA-1287) (2026-12-22) the rebuild took
  the header before the mark and the score held the publication `FOR UPDATE`, and six rebuild steps
  failed on that in production on 2026-12-22 before they were retried.
- The migration ships in its own release (part A of `STA-869`) before signed-in Zero publishes the
  new columns (part B, `STA-1019`) and before the web reads them (part C).
- **No build-time parity gap on Zero (STA-1019 rulings 5 and 6).** The two values REST reads live
  and a row stores follow the event that changes them, each after locking the stored header
  `FOR NO KEY UPDATE` as a rebuild's write does. `_register_dataset` runs `refresh_round_ids` in
  its own transaction when it numbers a new round; the build sets `round_id` with the same
  `_stored_round_ids` statement. A newly logged level is relabelled by the follow ask
  `record_observed_efforts` already writes: `finish_ask` runs `refresh_public_rows`, which
  serializes that digest's rows again, so the ingest takes no stored header lock its commit-time
  settle could take in the opposite order. Contributor names and `latest_analysis_id` are live.
- **Contributor ids (STA-1019 rulings 1 and 6).** A credited share's `user_id` is published for
  `people.names`; REST sends only `contributor_label` names. A signed-in reader can therefore link
  one contributor across rounds and datasets where REST shows only `Contributor`, and read that
  account's role through `people.names`.
- No row limit on Zero; REST's snapshot `limit=1000` is unchanged.
- The part B migration rewrites `stored_dataset_round_rows` once, under its `ACCESS EXCLUSIVE` lock,
  for the random `row_id` default and the stored generated column.
- **Custom benchmarks (`stored_benchmark_rounds`) left out:** custom benchmark stored rounds are
  not published over Zero, are scoped to one benchmark owner's principal (which may legitimately
  include private tasks and private runs via explicit shares or org membership), and already fall
  back to live reads when absent; commit-time public withdrawal applies only to public
  `stored_dataset_rounds`.
