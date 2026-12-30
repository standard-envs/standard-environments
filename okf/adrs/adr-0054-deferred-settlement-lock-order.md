---
type: adr
title: "ADR-0054: Shared deferred settlement lock order and narrowed early constraint checks"
description: "Fix the commit-time trigger settlement order across campaign keys, stored-page flags, stored dataset rounds (ADR-0053), custom benchmark run-group revisions (STA-868A), campaign viewers (STA-1024-A), and public Analyze grants (STA-1034), and prohibit runtime SET CONSTRAINTS ALL IMMEDIATE by naming only the intended validators in dataset publication and analysis deletion."
resource: "services/api/src/ge_api/services/harbor_dataset_publish.py"
tags: [adr, database, postgres, triggers, locking, campaigns, leaderboard]
status: stable
timestamp: "2026-12-16"
sources:
  - "services/api/migrations/versions/20261230_reader_page_grants.py"
  - "services/api/migrations/versions/20261230_authorized_benchmark_rounds.py"
  - "services/api/src/ge_api/services/harbor_dataset_publish.py"
  - "services/api/src/ge_api/services/analysis_deletion.py"
  - "services/api/src/ge_api/services/gate.py"
  - "services/api/src/ge_api/services/lock_order.py"
  - "services/api/src/ge_api/services/campaign_keys.py"
  - "services/api/src/ge_api/services/stored_page_flags.py"
  - "services/api/migrations/versions/20261216_ordered_wave1_keys_before_flags.py"
  - "services/api/src/ge_api/services/stored_dataset_round_withdrawal.py"
  - "services/api/migrations/versions/20261217_public_analyze_status.py"
  - "services/api/migrations/versions/20261230_authorized_analyze_board_grants.py"
  - "services/api/migrations/versions/20261230_dataset_analyze_board_grants.py"
  - "services/api/migrations/versions/20261230_judge_sources.py"
  - "services/api/src/ge_api/services/agent_verdict_rows.py"
related:
  - "okf/adrs/adr-0126-public-custom-benchmark-rounds.md"
  - "okf/adrs/adr-0061-public-analyze-boards.md"
  - "okf/adrs/adr-0125-authorized-analyze-board-grants.md"
  - "okf/adrs/adr-0053-stored-dataset-rounds-withdrawal.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/campaigns.md"
links:
  - "https://linear.app/standard-environments/issue/STA-868"
  - "https://linear.app/standard-environments/issue/STA-1024"
  - "https://linear.app/standard-environments/issue/STA-1026"
---

# ADR-0054: Shared deferred settlement lock order and narrowed early constraint checks

Two upcoming commit-time projections—custom benchmark run-group freshness revisions
([STA-868](https://linear.app/standard-environments/issue/STA-868)) and sparse `campaign_viewers`
maintenance ([STA-1024](https://linear.app/standard-environments/issue/STA-1024))—join existing
deferred triggers (`campaign_keys_settle`, `stored_page_flags`, `stored_page_mark_flag_*`, and
`stored_dataset_rounds_settle` from [ADR-0053](adr-0053-stored-dataset-rounds-withdrawal.md)).
PostgreSQL orders deferred constraint triggers by when their source rows were written rather than
by trigger name across distinct statements. In addition, runtime `SET CONSTRAINTS ALL IMMEDIATE`
calls in dataset publication (`harbor_dataset_publish._publish_locked`) and analysis deletion
(`analysis_deletion.delete_analysis`) flushed every queued deferred trigger mid-transaction before
later locks and writes, breaking the commit-end lock order.

## Decision

1. **Five-pass commit settlement order.** Application transactions take their existing source locks
   first (`lock_order.py`). Deferred commit-time settlement then runs in five ordered passes using
   transactional marker hops (`DEFERRABLE INITIALLY DEFERRED` constraint triggers), so no
   projection acquires a parent lock after settling or modifies earlier sources:
   - **Pass 1 (ordered keys-before-flags and capture/queueing):** Since revision `c4f8a1d7e2b9`
     ([STA-1026](https://linear.app/standard-environments/issue/STA-1026)),
     `settle_campaign_keys()` delegates to `settle_campaign_keys_for_tx(p_txid bigint)`
     (`campaign_keys.py`), and both `refresh_stored_page_flags()` (`score_refresh_queue`) and
     `refresh_stored_page_mark_flag()` (`analyze_board_parts`, `stored_page_flags.py`) invoke
     `PERFORM settle_campaign_keys_for_tx(txid_current());` before updating any stored-page table
     (`analyze_group_stats`, `analyze_model_stats`, `analyze_dataset_model_stats`,
     `analyze_dataset_stats`, followed since `881ae12f63b4` by
     `analyze_reader_group_stats` and `analyze_reader_model_stats`).
     Trigger-name ordering cannot enforce this across distinct source
     tables because PostgreSQL executes deferred triggers in FIFO statement-enqueue order, and
     deferring page flags to pass 2 via a new pending table would collide with
     `stored_dataset_rounds_settle`. Factoring `settle_campaign_keys_for_tx` guarantees campaign
     key advisory locks always precede stored-page row locks in pass 1 using `CREATE OR REPLACE
     FUNCTION` only (zero table locks, preserving the `9c4e7a2d5f18` per-task `OFFSET 0` queue
     probes); subsequent `campaign_keys_settle` or flag callbacks hit the empty `IF NOT EXISTS`
     PK-prefix check. `zz_sdr_*` still queues `(txid, source, id)` rows into
     `stored_dataset_rounds_pending`; STA-868A statement triggers write pending groups and enqueue
     a pass-1 marker; STA-1024-A captures changed `(campaign_id, user_id)` pairs (including its
     rolling-version bridge without taking viewer locks early) and enqueues its pass-1 marker.
   - **Pass 2 (dataset rounds):** `stored_dataset_rounds_settle` drains
     `stored_dataset_rounds_pending` once, locking `stored_dataset_rounds` in
     `ORDER BY dataset_id FOR UPDATE` and never writing `analyze_board_parts` (ADR-0053). The
     STA-868A and STA-1024-A markers advance to pass 3.
   - **Pass 3 (custom benchmark revisions and rounds):** The marker step
     upserts FK-free `run_group_revisions` in ascending `group_id` order. In that
     same function, pending rounds changes then take transaction advisory lock
     `(870, 1)`. A separate READ COMMITTED statement withdraws matching public
     and audience-specific rounds grants together and replaces their requests,
     even for access changes that queued no revision
     ([ADR-0126](adr-0126-public-custom-benchmark-rounds.md)).
   - **Pass 4 (campaign viewers, STA-1024-A):** One deferred pass acquires
     distinct transaction advisory locks for affected `(campaign_id, user_id)` pairs in numeric
     order within an independent namespace, recomputes from the three participant sources in a
     separate fresh `READ COMMITTED` statement after waiting, and updates FK-free `campaign_viewers`.
   - **Pass 5 (public and authorized Analyze boards, STA-1034)** takes a separate transaction
     advisory lock `(1034, 1)` after four marker hops. Since `881ae12f63b4`, a separate
     statement under that lock handles reader withdrawals and requests before the
     owner projections ([ADR-0129](adr-0129-reader-page-grants.md)).
     In a fresh READ COMMITTED statement
     `settle_public_analyze` withdraws changed grants from `public_analyze_boards` and
     `analyze_board_grants`, deletes asked boards' denied outcomes (revision `1e2ab0933b2e`),
     swaps grants changed only by a rebuild for `waiting=true` outcomes (revision `5b0e71c4da92`),
     applies selective archive withdrawal through `public_analyze_archives` while skipping
     `deletion_started_at IS NOT NULL` discovery (revision `1034a9c2e4f1`), discovers published
     dataset boards (`analyze_dataset_stats`, `analyze_dataset_model_stats`) alongside custom
     boards (revision `1034d4a7c8b2`), and records requests.
     The worker takes this lock only for registration and publication after its source reads.
     Neither path writes earlier sources or locks their rows. See
     [ADR-0061](adr-0061-public-analyze-boards.md) and
     [ADR-0125](adr-0125-authorized-analyze-board-grants.md).
2. **No runtime `SET CONSTRAINTS ALL IMMEDIATE`.** Early integrity checks name only their own
   deferrable constraints, matching `gate.py` (`trg_gate_history_complete`,
   `trg_gate_rungs_complete`, `trg_gate_trials_complete`):
   - `harbor_dataset_publish._publish_locked` forces only `CANONICAL_VALIDATION_CONSTRAINTS`
     (`trg_canonical_dataset_membership_publication`,
     `trg_canonical_dataset_membership_publication_id`, `trg_canonical_dataset_membership_tasks`,
     `trg_canonical_component_binding`, `trg_canonical_app_binding_reviewed`,
     `trg_canonical_app_binding_private`, `trg_canonical_task_app_binding_tasks`,
     `trg_canonical_task_app_binding_reviewed`, `trg_canonical_task_app_binding_private`)
     `IMMEDIATE` and immediately restores those nine names to `DEFERRED`.
   - `analysis_deletion.delete_analysis` forces only `PREDECESSOR_CONSTRAINT`
     (`fk_analyses_previous_analysis_id`) `IMMEDIATE` through the delete loop and flush, and
     commits the database transaction inside the same `IntegrityError` rollback/stale handler
     **before** calling `run_files_store.delete_prefix(run_files(id))`. A predecessor violation or
     commit-time failure leaves both rows and stored files intact. Post-commit `delete_prefix` runs
     best-effort per analysis (logging failures without aborting remaining prefixes or caller
     workflow wakes): no live `analyses` row points to missing files, CAS report roots are already
     durably recorded in `deleted_analysis_trees` (`remember_deleted_analysis_trees`) for
     `sweep_content_store`, and deleted IDs are recorded in `deleted_analysis_runs` for audit/manual
     cleanup of any leftover `plugin-runs/{analysis_id}/` named objects.
   - Drift tests (`services/api/tests/test_narrow_immediate_constraints.py`) verify that both
     constants match the active deferrable constraints installed by Alembic migrations.
3. **Rollout order.** This no-migration prerequisite deploys across all API and worker binaries
   before either the STA-868A or STA-1024-A trigger migration ships; each subsequent trigger
   migration ships in a release of its own.
4. **Judge source catalog watch (STA-1920 P2).** Worker startup and deferred catalog triggers
   take transaction advisory lock `(1920, 1)` before the ordered viewer marker locks. The
   trigger reads the deployment watch in a separate statement after acquiring the lock.
   Startup persists the new watch and marks viewers in the same transaction. A catalog
   write that commits across a gateway switch is classified against the watch it can see
   under that lock. This lock is independent of the five-pass settlement chain.

## Real-schema verification

- **Migrated PG 18.7 replay (Alembic head `8e0d251960a9`):** Verified all 10 named constraints
  exist in `pg_constraint` as `DEFERRABLE INITIALLY DEFERRED`. Confirmed four invalid publication
  mutations (membership count mismatch, unapproved component, dual reviewed/private app binding,
  unbound task app identity) raise SQLSTATE `23514` at `SET CONSTRAINTS <9 names> IMMEDIATE`, and
  a surviving analysis follow-up raises `23503` at `DELETE FROM analyses`. Against the real
  `campaign_keys_settle`, `stored_page_flags`, and `zz_sdr_*`/`stored_dataset_rounds_settle`
  triggers plus scratch pass-3/pass-4 marker drains, `SET CONSTRAINTS ALL IMMEDIATE` fired
  `wave4:viewers` ahead of later publication projection and ahead of `DELETE FROM analyses`,
  whereas the named checks kept all four waves at `COMMIT` in exact order
  (`wave1 -> wave2 -> wave3 -> wave4`) across forward and reverse source orders, rolled-back
  savepoints, and concurrent opposing-order wave-3/wave-4 commits (`rev_deltas=(2, 2)`, zero
  pending/marker residue). Ran a real end-to-end `delete_analysis()` transaction against migrated
  PG 18.7 (`8e0d251960a9`) deleting a `ready` `completed_rounds` analysis, its dependent comparison,
  `analysis_files`, and `improvement_issues` while clearing a surviving follow-up: `session.commit()`
  completed before `delete_prefix`, `completed_rounds.latest_analysis_id` cleared to `NULL`,
  `deleted_analysis_runs` (2 rows) and `deleted_analysis_trees` (2 roots) committed, and 0 inserts
  landed in `stored_dataset_rounds_pending` or `campaign_key_pending` in
  that run. The static transitive trigger closure of `delete_analysis` is **unverified** and not
  relied upon because file deletion now runs after `session.commit()`.
- **Wave-1 ordered drain resolution ([STA-1026](https://linear.app/standard-environments/issue/STA-1026), revision `c4f8a1d7e2b9`):**
  Before `c4f8a1d7e2b9`, head `8e0d251960a9` (`READ COMMITTED`, `deadlock_timeout=100ms`, zero
  `SET CONSTRAINTS`) deadlocked with SQLSTATE `40P01` in **20/20** natural concurrent commits on
  both `campaigns` vs `score_refresh_queue` (`stored_page_flags`) and `campaigns` +
  `score_refresh_queue` vs `analyze_board_parts` `["stale"]` mark (`stored_page_mark_flag_insert`),
  and in the deterministic opposite `SET CONSTRAINTS` step (`campaign_keys_settle` vs
  `stored_page_flags`). A catalog audit of all 80 deferrable non-internal triggers (37 functions)
  at `8e0d251960a9` confirmed zero deferrable triggers write to `campaigns`, `tasks`,
  `canonical_dataset_tasks`, or `custom_benchmarks`, and only `refresh_stored_page_flags` and
  `refresh_stored_page_mark_flag` update the four stored-page tables. After `alembic upgrade head`
  (`c4f8a1d7e2b9`), the same PG 18.7 proof recorded **0/20** `40P01` across queue `INSERT`, queue
  `UPDATE OF failed_at`, queue `DELETE`, mark `INSERT`, mark `DELETE`, concurrent wave-1 + wave-2
  (`stored_dataset_rounds_settle`) dataset commits, and `committed`/`committed` on the
  deterministic `SET CONSTRAINTS` step, with exact flags across all four stored-page tables plus
  `public_benchmark_parts`, clean `ROLLBACK TO SAVEPOINT` isolation, zero pending residue, clean
  `downgrade 8e0d251960a9` / `upgrade head` round-trip, and `+2.42%` warm median overhead
  (`122.55 ms` -> `125.52 ms`, ~`5.9 µs`/row; cold `121.88 ms` -> `127.15 ms`; populated batch
  `+0.80%`, `235.86 ms` -> `237.76 ms`) on a 500-row empty-pending `score_refresh_queue` batch.

## Consequences

- Dataset publication and analysis deletion preserve exact in-method failure attribution without
  firing `campaign_keys_settle`, `zz_sdr_*`, `stored_dataset_rounds_settle`, or future STA-868A /
  STA-1024-A drains early.
- Revision `c4f8a1d7e2b9` (`STA-1026`) closes the pre-existing wave-1 `campaign_keys_settle` vs
  `stored_page_flags` / `stored_page_mark_flag_*` deadlock in an additive function-only migration
  release ahead of STA-868A and STA-1024-A.
- STA-868A and STA-1024-A can land in either order once `LOCK-ORDER-PRE` and `STA-1026` roll out,
  with `campaign_viewers` in pass 4. Public Analyze grants follow them in pass 5.
