---
type: adr
title: "ADR-0058: Freshness counters and snapshot reads for custom benchmark stored rounds"
description: "Maintain a private FK-free per-run-group freshness revision counter settled in ADR-0054 pass 3 from a single trigger registry over `trial_outcomes` and both `MEMBERSHIP_TABLES` arms, add a noncycling identity `generation` and deferred private coverage columns to `stored_benchmark_rounds`, and compare the held generation with visible group revisions before checking for missing settled trials on GET and pause release."
resource: "services/api/src/ge_api/services/run_group_freshness.py"
tags: [adr, database, postgres, triggers, leaderboard, custom-benchmarks]
status: stable
timestamp: "2026-12-16"
sources:
  - "services/api/src/ge_api/services/run_group_freshness.py"
  - "services/api/src/ge_api/services/run_group_membership.py"
  - "services/api/src/ge_api/services/custom_benchmark_run_scores.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "services/api/src/ge_api/services/dataset_leaderboard.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/db/tables/stored_rounds.py"
  - "services/api/migrations/versions/20261216_run_group_freshness_counter.py"
related:
  - "okf/adrs/adr-0053-stored-dataset-rounds-withdrawal.md"
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-868"
---

# ADR-0058: Freshness counters and snapshot reads for custom benchmark stored rounds

[STA-868](https://linear.app/standard-environments/issue/STA-868): `custom_benchmark_run_scores._finished_trial_missing`
and `stored_rounds_behind` previously scanned every eligible graded and ungraded trial across a custom
benchmark's run groups to detect whether a stored rounds header lacks a newly settled trial, costing
1,412–2,270 ms on repeated wide owner reads (and ~207–245 ms on synthetic 4.7k–11k pair PG 18.7
datasets in EXP-868B). Reusing the existing per-group architecture without polling, timers, or caps
requires an in-commit freshness signal settled in [ADR-0054](adr-0054-deferred-settlement-lock-order.md)
pass 3 and a per-header coverage proof captured atomically with the stored page.

## Decision

1. **Single source registry and shared membership arms.**
   `run_group_membership.MEMBERSHIP_TABLES = (RunGroupJob, RunGroupAttemptExecution)` is the one
   definition of run-group job membership shared by `group_job_membership` and
   `run_group_freshness.FRESHNESS_SOURCES`. `FRESHNESS_SOURCES` covers `trial_outcomes` and both
   membership arms, tracking additions to a superset of possibly missing trials:
   - `trial_outcomes`: newly added `(root_agent_job_id, trial_id)` pairs where
     `root_agent_job_id IS NOT NULL AND (eligible OR ungraded)`, mapped to distinct `group_id`s
     through both `MEMBERSHIP_TABLES` arms (`UNION`).
   - `run_group_jobs` and `run_group_attempt_executions`: newly added `(group_id, job_id)` pairs,
     queuing each destination `group_id` even if no qualifying outcome exists yet.
   - Each watched table gets one statement trigger function (`SET jit = off`) and two `AFTER`
     statement triggers (`INSERT` with `NEW TABLE AS rgr_new_rows`, `UPDATE` with `OLD TABLE AS
     rgr_old_rows NEW TABLE AS rgr_new_rows`; no `UPDATE OF`, distinct `EXCEPT` set difference, no
     `DELETE` triggers). Lost pairs, `DELETE`/cascade alone, arm switches retaining qualification
     (`eligible` <-> `ungraded`), `projected_at`-only updates, failure/reward/metadata updates, and
     retry decision/timestamp updates queue nothing.
   - Migration `20261216_run_group_freshness_counter.py` (revision `868a9c4e2d1f`) freezes the
     exact DDL produced by `freshness_sql()` / `freshness_downgrade_sql()`, verified by
     `test_migration_matches_freshness_registry_sql`.
2. **Private FK-free counter, pending queue, and ADR-0054 pass-3 settlement.**
   - `run_group_revisions (group_id uuid PK, revision bigint NOT NULL DEFAULT 0)`: FK-free, absent
     means `0`, never reset or recycled across deletions, kept out of Zero.
   - `run_group_revision_pending (txid xid8 NOT NULL DEFAULT pg_current_xact_id(), group_id uuid
     NOT NULL, PK (txid, group_id))`: transactional deduplication using `xid8` so read-only callers
     can inspect `pg_current_xact_id_if_assigned()` without assigning an XID.
   - `run_group_revision_markers (txid xid8 NOT NULL DEFAULT pg_current_xact_id(), stage smallint
     NOT NULL CHECK (stage IN (1, 2, 3)), PK (txid, stage))`: when a source trigger inserts at least
     one pending row (`RETURNING group_id`), it enqueues `(pg_current_xact_id(), 1)`. The single
     `DEFERRABLE INITIALLY DEFERRED` constraint trigger `run_group_revision_marker_step`
     (`settle_run_group_revisions()`, `SET jit = off`) deletes `(NEW.txid, NEW.stage)`, advances
     stage `1 -> 2` (past wave-1 campaign keys and stored-page flags) and `2 -> 3` (past wave-2
     `stored_dataset_rounds_settle`), and at stage `3` deletes the transaction's pending rows and
     atomically upserts `run_group_revisions` in ascending `ORDER BY group_id`, taking zero dataset,
     mark, or stored-page locks and leaving pass 4 free for `campaign_viewers`.
   - Rollback and savepoint rollback discard pending rows and markers transactionally.
3. **Header identity and shadow coverage writer (Slice A boundary).**
   - `stored_benchmark_rounds` gains noncycling `generation bigint GENERATED ALWAYS AS IDENTITY NOT
     NULL` (assigned on every insert, including legacy writers) and nullable deferred private columns
     `coverage_group_ids uuid[]`, `coverage_group_revisions bigint[]`, and `coverage_omissions jsonb`
     (`deferred=True` in SQLAlchemy so existing header reads ignore them; `NULL` means unknown).
   - `rounds_for_store` runs `capture_rounds_coverage` as one SQL statement in the existing
     `reading(sessions)()` read phase immediately after `_stored_coverage`: starting from every
     `run_groups` row of the benchmark (including empty and invisible groups), left-joining distinct
     `MEMBERSHIP_TABLES` links, `run_group_revisions` (`coalesce(..., 0)`), and unfiltered qualifying
     `trial_outcomes` outside `page_trial_ids`, with no viewer, lineage, purge, version, or
     settlement filter.
   - `_write_stored_rounds` persists the canonical UUID-ordered `coverage_group_ids`,
     `coverage_group_revisions`, and sparse `coverage_omissions` alongside the existing delete/insert
     replacement and `pg_notify('ge_live_changes', 'scores')`, leaving `generation` to PostgreSQL
     identity.
   - **Slice A kept all readers unchanged** (`stored_rounds_page`, `_finished_trial_missing`,
     `stored_rounds_behind`, `GET /custom-benchmarks/{id}/rounds`).
     Slice B uses the coverage after the separate migration release.
4. **Online attachment invariant.**
   Ordinary live writers create grouped jobs and memberships atomically before worker claim. An
   exceptional online attachment of an already-live running root is unsafe without external
   serialization against score projection and requires family-lock serialization or quiesced repair
   with certificate invalidation.

## Reader contracts (STA-868B and STA-868C)

Revisions and coverage together can rule out missing trials. Access still comes from benchmark,
group, trial and task checks. A grant change or newly settled retry can make an omitted
trial count even at the same revision.

For a live published benchmark, the rounds GET uses the benchmark row from
`owned_detail` in the same snapshot. It checks each counted trial, including
ungraded trials, and checks task access separately for header tasks outside that
trial set. A readable trial can count after its task version becomes private.
For other benchmarks, compare each graded and ungraded trial with the slot
its root job launched in this benchmark. Check access to the trial's task
version when it differs from that slot or no slot matches. Launching that
version in another group cannot exempt the regrade. Both paths keep the
original task IDs for freshness.

Both readers hold the header generation and its graded plus ungraded trial IDs.
`rounds_candidates` compares the matching header with the viewer's current
`visible_run_scope` in one statement, restricted to the requested group when supplied.
A newly visible group absent from the proof, a changed counter (absent means zero)
or a group pending in this transaction needs a fresh check. With no such group and
no visible omissions, the probe returns false without binding the page IDs or
discovering outcomes. Organization access may itself consult jobs and trials.

- The rounds GET starts `REPEATABLE READ READ ONLY` before `owned_detail`. Authorization,
  totals, the lateral page read and both flags share this snapshot. Both page queries
  require the authorized generation and timestamp. A commit during the request is
  visible on a later read. For changed groups, find qualifying outcomes through both
  membership arms. Combine these IDs with omissions from unchanged visible groups,
  exclude held IDs with `!= ALL`, and check surviving leaves and their current lineage
  roots against the full authorized slot set.
- Pause release keeps its writing session at `READ COMMITTED`. On any uncertainty,
  including pending writes or a visible omission, each exact statement considers every
  scoped trial. A candidate list from a previous statement could miss a new commit.
  A missing header still requires no rebuild on pause.
- A generation miss, legacy NULL proof, mismatched arrays, duplicate or null keys,
  invalid revisions or malformed visible omissions require the unrestricted check
  against the held IDs. Empty arrays are valid. A NULL element in the held IDs
  preserves PostgreSQL's unknown result for an absent ID under `!= ALL`.

When a live published benchmark has candidates, the rounds GET uses
the published scope (`_group_round_scope` with no viewer) and checks graded and
ungraded candidates in one query.
The snapshot fixes the same publication, archive and deletion state that the
per-viewer scope would check at each join. Other exact checks still ask for a
graded match first, then an ungraded one. Both paths retain the same visibility,
purge, slot, version, lineage, group and settlement rules with
`paused=False`. Private slots have a constant version rank, so every ordinal in
a configuration, pool and slot has just one representative. Existence uses
`_scoped_stored_trials` without the two ranking windows. Page ranking is unchanged.

Since 2026-12-23 (STA-868) the exact check and the trial access check before it are built
once per process and shape by `viewer_statement`, and each read binds its own values. The
key holds flags alone: the published rules or a viewer who is or is not an operator, one run
or the whole benchmark, graded or ungraded, candidates known or not. At most 24 statements
are kept, 18 for the exact check and 6 for the access check. The access check still asks the
shared-run rule only about trials the plain rule leaves: asking it about the whole set in one
step was 21% slower than before for a contributor with one such trial among 8,983 under a
custom plan (fixture, 2026-12-23).

## Real-schema verification (Slice A)

Replayed on an isolated migrated PostgreSQL 18.7 cluster (`1b6d2fb52966` -> `868a9c4e2d1f`,
re-chained onto `859b4c2e1f0a` after PR #4082 merged; `READ COMMITTED`, `deadlock_timeout = 100ms`,
quiet interleaved 25-repeat `pg18_quiet_proof.py` via `board ran STA-868A` on commit `ca06632e8`;
`uptime` load `3.72` before, `3.91` after):

- **`generation` `ADD COLUMN` lock and table rewrite:** On 500 pre-existing `stored_benchmark_rounds`
  rows, `ALTER TABLE ... ADD COLUMN generation bigint GENERATED ALWAYS AS IDENTITY NOT NULL` took
  `AccessExclusiveLock` (plus `AccessShareLock`, `ShareLock` during the rewrite), **rewrote the
  table** (`relfilenode` changed), and completed in `3.874 ms` isolated (`3104.07 ms` full Alembic
  upgrade). Production `stored_benchmark_rounds` holds one row per built custom benchmark, and
  `services/api/migrations/env.py` applies `bound_lock_waits` (2 s `lock_timeout`) to every
  migration transaction.
- **No-op watched write cost (25 warm interleaved repeats on identical freshly seeded DBs, no
  `TRUNCATE` in loop; target `<= +10%`):**
  - `trial_outcomes` `projected_at`-only update (200 rows, 0 queued): `4.1384 ms` (min `1.4893`,
    max `7.3653`, WAL `74,168 B`) -> `4.3367 ms` (min `1.6958`, max `6.8470`, WAL `74,544 B`),
    **`+4.79%`**, WAL delta `+376 B` (0 revision bumps).
  - `run_group_attempt_executions` retry-decision update (100 rows, 0 queued): `2.0156 ms` (min
    `1.8623`, max `4.5819`, WAL `11,096 B`) -> `2.0667 ms` (min `1.9280`, max `4.8400`, WAL
    `11,072 B`), **`+2.54%`**, WAL delta `-24 B` (0 revision bumps).
- **Queued write cost and pass-3 commit settle (25 warm interleaved repeats):**
  - `trial_outcomes` 50-row insert into 1 group: `1.8756 ms` (min `1.7157`, max `2.1930`, WAL
    `34,520 B`) -> `2.0797 ms` (min `1.8554`, max `2.5668`, WAL `35,712 B`; `+0.2041 ms`,
    `+1,192 B` WAL per queued group).
  - `run_group_jobs` 50-row insert into 1 group: `1.9862 ms` (min `1.7791`, max `2.6007`, WAL
    `44,208 B`) -> `2.1339 ms` (min `2.0009`, max `2.4803`, WAL `48,496 B`; `+0.1477 ms`,
    `+4,288 B` WAL per queued group).
  - Standalone pass-3 commit settle (10 queued groups): `0.3101 ms` median (min `0.2580`, max
    `0.5796`), `4,728 B` WAL (`~0.031 ms` and `~473 B` per settled group).
- **Behavior, `asyncpg` array binds, 4-pass lock order, and round-trip:** Passed `asyncpg` binary
  execution of `rounds_coverage_statement` with both empty `[]` and populated `uuid[]` binds, all
  write paths (`INSERT`, `UPDATE`, `ON CONFLICT DO UPDATE` both halves, `COPY`, `DELETE` no-op,
  `projected_at`-only no-op, `eligible <-> ungraded` arm switch no-op, metadata no-op, lost-pair
  no-op, regain, `NULL -> root`, root move, `trial_id` change, membership attach/move,
  retry-decision no-op, sibling savepoint rollback, total rollback), compiled
  `rounds_coverage_statement` + capture/commit order checks + legacy NULL header + failed-replace
  generation preservation, ADR-0054 4-pass lock order (`pass1:campaign_keys ->
  pass1:stored_page_flags -> pass2:stored_dataset_rounds -> pass3:run_group_revisions ->
  pass4:campaign_viewers`) in both forward and reverse source orders, 10 concurrent opposing-order
  4-pass commit pairs (`0/10` deadlocks, exact `(20, 20)` deltas, `(0, 0, 0)` pending/marker
  residue), and `downgrade 1b6d2fb52966` -> `upgrade head` round-trip.

## Reader measurements (Slice B)

On 2026-12-16, isolated PostgreSQL 18.7 at schema `3df9c1a670b2` ran the old
and new probes in alternating order on the same data. On the 660-task owner page
with 255 groups and 9,039 trial IDs, median time fell from 321.54 to 4.46 ms over
ten warm pairs and from 278.83 to 16.87 ms over three pairs with PostgreSQL
restarted before each probe. The OS cache stayed warm. The full GET returned the
same 510 rows and flags.

The 8-ID contributor page initially had a stored revision of 0 and a live revision
of 1. The extra check excluded all eight held trials. After recapture, the clean
probe took 25.35 ms versus 262.39 ms warm (10.35×). With cold shared buffers it
took 83.34 ms versus 504.40 ms (6.05×), below the 10× target. One-minute load
during those ten warm and three cold pairs was 5.92–6.00.

In one writing transaction with a pending revision, the pause probe took 1,216.34 ms
versus 253.04 ms before the change. Five alternating pairs that requalified the
late outcome in a transaction did not repeat the slowdown. All five returned true
in both readers, with medians of 238.55 ms versus 407.41 ms at load 7.28–7.82.
The cause of the first slowdown and its production frequency remain unknown.

## Consequences

- Slice A shipped as one additive migration release ahead of `STA-868B` with unchanged readers.
  Rebuilds populate `coverage_*` columns immediately while existing headers remain `NULL`
  (`unknown`) until rebuilt.
- Adding `generation` as `GENERATED ALWAYS AS IDENTITY NOT NULL` rewrites `stored_benchmark_rounds`
  under `AccessExclusiveLock` once during the migration (measured `3.874 ms` on 500 rows).
- **Stored dataset rounds parity note:** `stored_dataset_rounds` does not receive this per-run-group
  freshness proof because public dataset rounds already use commit-time withdrawal (`withdrawal_seq`,
  `published`, `scores_updating`, `scores_stale`) under [ADR-0053](adr-0053-stored-dataset-rounds-withdrawal.md)
  and never run custom-benchmark `_finished_trial_missing` probes.
- No timers, caps, polling, Zero publication changes, or follow-up schema migrations are required
  for `STA-868B`.
