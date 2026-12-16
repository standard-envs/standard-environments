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
   `analyses` for ready non-owner-only round analyses.
2. **Narrowing-only hot-table triggers and one set-based deferred commit pass.**
   Row triggers on `tasks`, `job_submissions`, `trials`, `task_run_returns`,
   `draft_revision_runs`, `canonical_dataset_tasks`, and `analyze_board_parts` (`why = 'definition'`)
   use `UPDATE OF` and `WHEN` predicates so ordinary trial inserts, score writes, or non-narrowing
   updates queue nothing. Narrowing writes queue compact `(txid, source, id)` rows into
   `stored_dataset_rounds_pending`. One `DEFERRABLE INITIALLY DEFERRED` constraint trigger
   (`settle_stored_dataset_rounds()`) drains the transaction's pending rows in one set-based pass,
   expands affected datasets by family/returned-fork membership and stored arrays (`trial_ids`,
   `gap_task_ids`, `task_ids`, `board_id`, `dataset_id`), locks `stored_dataset_rounds` strictly
   in `ORDER BY dataset_id FOR UPDATE`, never writes `analyze_board_parts`, increments
   `withdrawal_seq`, and flips `published = false` whenever a direct dataset/definition change
   occurred, any trial in `trial_ids` fails public readability (`r.job_id IS NOT NULL`, unpurged,
   non-private, non-draft, public/returned-fork task, preserving the `root_of_kept_regrade`
   exception), or any task in `gap_task_ids` ceased to be public.
3. **Rebuild fencing and unmarked recovery.** `_rebuild_rounds_header` reads `withdrawal_seq`
   before calling `dataset_rounds_for_store` and checks it inside `Computed.fresh` after locking
   the dataset and header (`_lock_dataset` -> `_lock_header`). If `withdrawal_seq` moved, the
   rebuild skips storing and returns `RebuildPass(again=True)`. `marked_owners(owed=True)`,
   `_rebuild_rounds_header`, and `_backfill_dataset_headers` also recover any `published = false`
   header even when no `analyze_board_parts` mark exists. `score_projection._removes()` also
   treats private jobs, owner-only trials, draft-linked jobs, and trial-less jobs as removals.
4. **Live wake and flag parity.** `AFTER UPDATE OF published ON stored_dataset_rounds` fires
   `pg_notify('ge_live_changes', 'leaderboard:' || NEW.dataset_id)` when `OLD.published IS
   DISTINCT FROM NEW.published`. `refresh_stored_page_flags` and `refresh_stored_page_mark_flag`
   also maintain `stored_dataset_rounds.scores_updating` and `scores_stale` using public tasks
   only and locking in `ORDER BY dataset_id FOR UPDATE`. REST `stored_dataset_leaderboard`
   answers `building=True` immediately when `published` is false while keeping
   `_dependencies_revoked_expr()` (with `Trial.job_id IS NOT NULL`) as a logged defense-in-depth
   parity check; signed-out REST behavior is unchanged.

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
