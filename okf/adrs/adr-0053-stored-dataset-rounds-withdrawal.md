---
type: adr
title: "ADR-0053: Withdraw stored dataset rounds in the write transaction and fence concurrent rebuilds"
description: "Stored dataset rounds carry a commit-maintained publication gate (`published`, `withdrawal_seq`, `gap_task_ids`, `complete_round_count`, `scores_updating`, `scores_stale`) settled once per transaction by deferred SQL triggers so revoked evidence or hidden gap tasks withdraw in the writer's own commit, wake settled REST tabs via `pg_notify`, and fence any in-flight rebuild without timers, polling, caps, or in-memory state."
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
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/live-events.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
links:
  - "https://linear.app/standard-environments/issue/STA-869"
  - "https://linear.app/standard-environments/issue/STA-1018"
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
   checks it inside `Computed.fresh` after locking the dataset and header (`_lock_dataset` ->
   `_lock_header`). If `withdrawal_seq` moved, the rebuild skips storing and returns
   `RebuildPass(again=True)`. `_replace_rows` writes `scores_updating = updating or bool(marks)`
   without predicting mark clearance; if `clear_mark` subsequently deletes the mark,
   `zz_sdr_flag_board_mark_delete` clears `scores_updating` in the same commit, whereas if
   `clear_mark` converts a `DATA`/`DEFINITION` mark with nonempty `changes` into a `SCORE` mark
   (or `hold_mark` holds it), `scores_updating` stays `true`. `marked_owners(owed=True)`,
   `_rebuild_rounds_header`, and `_backfill_dataset_headers` also recover any `published = false`
   header even when no `analyze_board_parts` mark exists. `score_projection._removes()` also
   treats non-insert private jobs, owner-only trials, draft-linked jobs, and trial-less jobs as
   removals.
4. **Live wake, backfill parity, and REST defense-in-depth.** `AFTER UPDATE OF published ON
   stored_dataset_rounds` fires `pg_notify('ge_live_changes', 'leaderboard:' || NEW.dataset_id)`
   when `OLD.published IS DISTINCT FROM NEW.published`. The migration backfill sets `published =
   false` if any stored incomplete row's `missing_ordinals` points to a non-public or missing
   canonical task, in addition to definition marks and revoked `trial_ids`. REST
   `stored_dataset_leaderboard` answers `building=True` immediately when `published` is false
   while keeping `_dependencies_revoked_expr()` (with `Trial.job_id IS NOT NULL`) as a logged
   defense-in-depth parity check; signed-out REST behavior is unchanged.

## Consequences

- Zero post-commit exposure window across concurrent rebuilds, failed projections, and raw SQL
  writes, with no timers, polling, caps, or cross-request in-memory state.
- Deadlock-free with `score_projection` and rebuilds because `settle_stored_dataset_rounds()`
  locks only `stored_dataset_rounds` in `ORDER BY dataset_id FOR UPDATE` and never locks or writes
  `analyze_board_parts`.
- The migration ships in its own release (part A of `STA-869`) before signed-in Zero publishes the
  new columns (part B, `STA-1019`) and before the web reads them (part C).
- **Custom benchmarks (`stored_benchmark_rounds`) left out:** custom benchmark stored rounds are
  not published over Zero, are scoped to one benchmark owner's principal (which may legitimately
  include private tasks and private runs via explicit shares or org membership), and already fall
  back to live reads when absent; commit-time public withdrawal applies only to public
  `stored_dataset_rounds`.
