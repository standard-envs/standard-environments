---
type: adr
title: "ADR-0054: Shared deferred settlement lock order and narrowed early constraint checks"
description: "Fix the commit-time trigger settlement order across campaign keys, stored-page flags, stored dataset rounds (ADR-0053), custom benchmark run-group revisions (STA-868A), and terminal campaign viewers (STA-1024-A), and prohibit runtime SET CONSTRAINTS ALL IMMEDIATE by naming only the intended validators in dataset publication and analysis deletion."
resource: "services/api/src/ge_api/services/harbor_dataset_publish.py"
tags: [adr, database, postgres, triggers, locking, campaigns, leaderboard]
status: stable
timestamp: "2026-12-16"
sources:
  - "services/api/src/ge_api/services/harbor_dataset_publish.py"
  - "services/api/src/ge_api/services/analysis_deletion.py"
  - "services/api/src/ge_api/services/gate.py"
  - "services/api/src/ge_api/services/lock_order.py"
  - "services/api/src/ge_api/services/campaign_keys.py"
  - "services/api/src/ge_api/services/stored_dataset_round_withdrawal.py"
related:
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

1. **Four-pass commit settlement order.** Application transactions take their existing source locks
   first (`lock_order.py`). Deferred commit-time settlement then runs in four ordered passes using
   transactional marker hops (`DEFERRABLE INITIALLY DEFERRED` constraint triggers), so neither new
   projection acquires a parent lock after settling or modifies earlier sources:
   - **Pass 1 (existing keys, page flags, and capture/queueing):** `campaign_keys_settle`
     (`campaign_keys.py`) and legacy `stored_page_flags` / `stored_page_mark_flag_*` settle;
     `zz_sdr_*` queues `(txid, source, id)` rows into `stored_dataset_rounds_pending`; STA-868A
     statement triggers write pending groups and enqueue a pass-1 marker; STA-1024-A captures
     changed `(campaign_id, user_id)` pairs (including its rolling-version bridge without taking
     viewer locks early) and enqueues its pass-1 marker.
   - **Pass 2 (dataset rounds):** `stored_dataset_rounds_settle` drains
     `stored_dataset_rounds_pending` once, locking `stored_dataset_rounds` in
     `ORDER BY dataset_id FOR UPDATE` and never writing `analyze_board_parts` (ADR-0053). The
     STA-868A and STA-1024-A markers advance to pass 3.
   - **Pass 3 (custom benchmark run-group revisions, STA-868A):** One deferred pass consumes the
     transaction's pending revision rows and upserts FK-free `run_group_revisions` once per distinct
     group in ascending `group_id` order, taking no dataset, mark, or stored-page locks. If
     STA-1024-A ships before STA-868A, STA-1024-A reserves pass 3 by advancing its marker through
     pass 3 to pass 4.
   - **Pass 4 (terminal campaign viewers, STA-1024-A):** One terminal deferred pass acquires
     distinct transaction advisory locks for affected `(campaign_id, user_id)` pairs in numeric
     order within an independent namespace, recomputes from the three participant sources in a
     separate fresh `READ COMMITTED` statement after waiting, and updates FK-free `campaign_viewers`.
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

## Real-schema verification and known defect on `main`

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
- **Known wave-1 defect on `main` ([STA-1026](https://linear.app/standard-environments/issue/STA-1026)):**
  Main does not globally order `campaign_keys_settle` against legacy `stored_page_flags`. On the
  same migrated PG 18.7 schema (`8e0d251960a9`, `READ COMMITTED`, `deadlock_timeout=100ms`), two
  concurrent sessions touching disjoint task families (`fam_a`, `fam_b`) on one shared
  `analyze_group_stats` row and two `'filling'` campaigns (`c1`, `c2`) on one shared
  `custom_benchmarks` row in opposite orders (`UPDATE campaigns` then `INSERT score_refresh_queue`
  vs `INSERT score_refresh_queue` then `UPDATE campaigns`, zero `SET CONSTRAINTS`) deadlocked with
  SQLSTATE `40P01` in **20/20** natural concurrent commits (`refresh_stored_page_flags()` waiting
  on `analyze_group_stats` tuple lock while `campaign_keys_settle` waited on the
  `campaign_keys:<benchmark_id>` advisory lock). That pre-existing wave-1 inversion is tracked in
  `STA-1026` as an isolated follow-on database migration (draining pending campaign keys by `txid`
  before page-flag updates acquire stored-page row locks).

## Consequences

- Dataset publication and analysis deletion preserve exact in-method failure attribution without
  firing `campaign_keys_settle`, `zz_sdr_*`, `stored_dataset_rounds_settle`, or future STA-868A /
  STA-1024-A drains early.
- STA-868A and STA-1024-A can land in either order once this prerequisite rolls out, with
  `campaign_viewers` always settling last.
- Neither this ADR nor its prerequisite PR fixes the pre-existing wave-1 `campaign_keys_settle` vs
  `stored_page_flags` cycle (`STA-1026`).
