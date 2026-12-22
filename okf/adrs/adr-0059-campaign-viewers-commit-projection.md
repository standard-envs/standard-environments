---
type: adr
title: "ADR-0059: Sparse commit-time campaign_viewers projection in ADR-0054 pass 4"
description: "Maintain sparse `campaign_viewers` rows at commit in ADR-0054 pass 4 from a single trigger registry over `campaigns`, `run_groups`, `campaign_tasks`, and `users`, drop both `campaign_viewers` foreign keys, intercept top-level inserts via a `pg_trigger_depth() = 0` rolling-version bridge, and retire direct `store_campaign_viewer` application upserts."
resource: "services/api/src/ge_api/services/campaign_viewers.py"
tags: [adr, database, postgres, triggers, locking, campaigns, zero]
status: stable
timestamp: "2026-12-16"
sources:
  - "services/api/src/ge_api/services/campaign_viewers.py"
  - "services/api/src/ge_api/db/tables/campaigns.py"
  - "services/api/src/ge_api/services/campaigns.py"
  - "services/api/src/ge_api/services/run_groups.py"
  - "services/api/migrations/versions/20261216_campaign_viewers_commit_projection.py"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/adrs/adr-0058-custom-benchmark-rounds-freshness.md"
  - "okf/architectures/campaigns.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1024"
---

# ADR-0059: Sparse commit-time campaign_viewers projection in ADR-0054 pass 4

[STA-1024](https://linear.app/standard-environments/issue/STA-1024): Direct application upserts
(`store_campaign_viewer` in `campaigns.py` and `run_groups.py`) covered only `start_campaign`,
`join_campaign`, and `cancel_run_group`, leaving unbound `_claim` tiles, outside-score carries
(`_carry`, `adopt_scored`, `insert_follow_tiles`), restores, expiry, and cascades without viewer
maintenance. Because a missing row could mean either a spectator or an unrecorded participant,
`campaign-board.tsx` kept a `GET /campaigns/{id}` fallback whenever Zero returned `viewers: []`.
Maintaining `campaign_viewers` at commit across every source write—followed by Slice B repair and
Slice C reader switchover—lets a complete empty `viewers: []` mean spectator without expanding
`campaign_viewers` into a dense `users × campaigns` cross product.

## Decision

1. **Sparse participant contract (Zero publication unchanged).**
   `campaign_viewers` keeps its five published columns (`campaign_id`, `user_id`,
   `contributor_ref`, `group_ids`, `is_starter`), PK `(campaign_id, user_id)`, and
   `ix_campaign_viewers_user` (`services/zero/publication.json` untouched). A row exists if and
   only if the campaign exists in `campaigns` and the user matches at least one of the three arms:
   campaign starter (`campaigns.started_by`), submitter of a linked group (`run_groups.campaign_id`
   not null), or holder of a credited tile (`campaign_tasks.contributor_user_id` not null,
   including unbound claims and carried outside scores). Spectators hold no row.
2. **Drop both viewer foreign keys (`fk_campaign_viewers_campaign_id`, `fk_campaign_viewers_user_id`).**
   With parent FKs in place, an insert into `campaign_viewers` acquires `FOR KEY SHARE` on
   `campaigns` and `users` after the pass-4 viewer advisory lock, inverting deleter lock order
   (`campaigns` / `users` delete holding parent rows before cascading to `campaign_viewers`).
   Following `campaign_keys` (`db/tables/campaigns.py`), Slice A drops both viewer FKs and keeps
   all source FKs intact (`campaigns.started_by`, `run_groups.submitted_by`, and
   `campaign_tasks.contributor_user_id` all remain `ON DELETE RESTRICT` to `users`;
   `campaign_tasks.campaign_id` remains `ON DELETE CASCADE` and `run_groups.campaign_id` remains
   `ON DELETE SET NULL` to `campaigns`). To delete rows when a campaign or user is deleted—including
   pre-repair extra rows that existed before Slice B runs—the `campaigns` and `users` `AFTER DELETE`
   triggers union stored `campaign_viewers` rows for the deleted `campaign_id` or `user_id` into
   `campaign_viewer_pending`, and pass 4 deletes every non-surviving pair.
3. **Single source trigger registry and private `xid8` queue/markers.**
   `services/api/src/ge_api/services/campaign_viewers.py` (`VIEWER_SOURCES`) is the single
   definition of watched tables, events, key columns, filters, and delete prunes, rendered into
   statement-level transition-table triggers (`SET jit = off`, short-circuiting empty transition
   tables) and frozen verbatim in migration `20261216_campaign_viewers_commit_projection.py`
   (revision `1024a7c3e9b1`, verified by
   `test_migration_matches_campaign_viewers_registry_sql_and_exact_downgrade`):
   - `campaigns`: `AFTER INSERT`, `AFTER UPDATE` (symmetric `EXCEPT` on `(campaign_id, started_by)`),
     `AFTER DELETE` (source pair union stored `campaign_viewers` rows for `campaign_id`).
   - `run_groups`: `AFTER INSERT`, `AFTER UPDATE` (symmetric `EXCEPT` on
     `(group_id, campaign_id, submitted_by) WHERE campaign_id IS NOT NULL`, capturing `group_id`
     changes, attach/reparent/`SET NULL`, and submitter changes while ignoring cancel/pause/status
     updates and non-campaign groups), `AFTER DELETE` (`WHERE campaign_id IS NOT NULL`).
   - `campaign_tasks`: `AFTER INSERT`, `AFTER UPDATE` (symmetric `EXCEPT` on
     `(campaign_id, task_id, contributor_user_id) WHERE contributor_user_id IS NOT NULL`, capturing
     claims, carries, reassignments, and releases while ignoring state/reward/`group_id`/`job_id`/
     `trial_id` updates for the same contributor), `AFTER DELETE`
     (`WHERE contributor_user_id IS NOT NULL`).
   - `users`: `AFTER DELETE` (stored `campaign_viewers` rows for `user_id` via
     `ix_campaign_viewers_user`).
   - Private FK-free tables (not in Zero): `campaign_viewer_pending (txid xid8 NOT NULL DEFAULT
     pg_current_xact_id(), campaign_id uuid NOT NULL, user_id text NOT NULL, PK (txid, campaign_id,
     user_id))` and `campaign_viewer_markers (txid xid8 NOT NULL DEFAULT pg_current_xact_id(),
     stage smallint NOT NULL CHECK (stage IN (1, 2, 3, 4)), PK (txid, stage))`.
4. **Terminal ADR-0054 pass-4 settlement with sorted 2-arg advisory pair locks.**
   `campaign_viewer_marker_step` (`AFTER INSERT ON campaign_viewer_markers DEFERRABLE INITIALLY
   DEFERRED FOR EACH ROW EXECUTE FUNCTION settle_campaign_viewers()`, `SET jit = off`) deletes
   `(NEW.txid, NEW.stage)`, hops stages `1 -> 2 -> 3 -> 4` past pass 1 (`campaign_keys` /
   `stored_page_flags`), pass 2 (`stored_dataset_rounds`), and pass 3 (`run_group_revisions`), and
   at stage 4:
   - Drains `campaign_viewer_pending WHERE txid = NEW.txid` into local arrays.
   - Acquires distinct 2-arg transaction advisory locks (`VIEWER_LOCK_CLASS = 1528`, disjoint from
     `1525`–`1527` and all 1-arg locks) in ascending numeric order:
     `SELECT DISTINCT hashtext(p.campaign_id::text || ':' || p.user_id) AS lock_key ... ORDER BY
     lock_key OFFSET 0`, so hash collisions serialize without deadlocking.
   - In a **separate fresh `READ COMMITTED` statement** after waiting, recomputes `desired` from
     `campaigns`, `run_groups`, and `campaign_tasks` with no source row locks
     (`contributor_ref = left(encode(sha256(convert_to(campaign_id::text || ':' || user_id,
     'UTF8')), 'hex'), 16)`, `group_ids` sorted by `group_id`, `is_starter = (user_id =
     started_by)`), upserts only rows whose values changed (`IS DISTINCT FROM`), and deletes
     non-surviving affected pairs.
5. **Rolling-version bridge and retirement of direct upserts.**
   `cv_campaign_viewers_legacy_bridge` (`BEFORE INSERT ON campaign_viewers FOR EACH ROW WHEN
   (pg_trigger_depth() = 0) EXECUTE FUNCTION campaign_viewer_bridge_insert()`, `SET jit = off`)
   intercepts **every** top-level `INSERT INTO campaign_viewers` before `ON CONFLICT` index/row
   locks—covering both old API binaries running `store_campaign_viewer` during rolling deploys and
   any later top-level insert (including Slice B repair if it ever inserts directly rather than
   enqueuing into `campaign_viewer_pending` + `campaign_viewer_markers`). The bridge queues
   `(pg_current_xact_id(), NEW.campaign_id, NEW.user_id)` and stage-1 marker `(pg_current_xact_id(),
   1)` and returns `NULL`, so stale payloads are discarded and recomputed at pass 4; pass-4 writes
   run at trigger depth `>= 1` and bypass `WHEN (pg_trigger_depth() = 0)`. Direct
   `store_campaign_viewer` calls are retired from `campaigns.py` (`start_campaign`,
   `join_campaign`) and `run_groups.py` (`cancel_run_group`); `store_starter_may_end` stays intact.

## Slice B repair and audit

The application repair walks campaign IDs in order and queues source and stored
viewer pairs for the existing pass-4 settlement, one campaign per transaction. It
prints the cursor only after commit and can resume with `--after`; `--dry-run` reads
without writing. Its audit compares complete desired and stored rows in both
directions within one read-only repeatable-read transaction. The repair procedure
and the separate production approval are in the [migration runbook](../runbooks/approved-database-migrations.md#campaign-viewer-repair-sta-1024-b).

## Real-schema verification

Verified on an isolated migrated PostgreSQL 18.7 cluster (`2af575335cb5 -> 1024a7c3e9b1`,
re-chained onto `main`'s post-PR-4085 head `2af575335cb5` above
[ADR-0058](adr-0058-custom-benchmark-rounds-freshness.md) `STA-868A`;
`READ COMMITTED`, `deadlock_timeout = 100ms`, `board ran` log
`STA-1024-A-20261216T192627872518Z.log` on rebased commit `f724bd346`):

- **Upgrade, locks, FK drop/restore, and round-trip:** `upgrade 2af575335cb5 -> 1024a7c3e9b1`
  completed in `2,178.6 ms` (12 triggers installed, 0 viewer FKs remaining); lock modes observed:
  `AccessExclusiveLock` + `ShareRowExclusiveLock` on `campaign_viewers`, `campaigns`, `users`
  (dropping the two FKs and adding triggers), `ShareRowExclusiveLock` on `run_groups` and
  `campaign_tasks`. `downgrade 2af575335cb5` (`2,226.2 ms`) restored both
  `fk_campaign_viewers_campaign_id` and `fk_campaign_viewers_user_id`; re-upgrade completed in
  `2,512.8 ms`. `EXPLAIN` confirmed `Unique -> Sort (Sort Key: hashtext(...))` ahead of
  `pg_advisory_xact_lock(1528, ordered.lock_key)`.
- **Sequential lifecycle (20/20 cases, all `(0, 0, 0)` missing/extra/wrong and `0` pending/markers):**
  reservation (`starting`, 0 keys), activation (`filling`, 1 key), unbound claim (`alice` + `carol`),
  reassignment with unrelated sibling tile (`queued=[alice, bob]`, `carol` untouched), unbound
  release, sorted multi-group bind, release with remaining group, `group_id` change for same
  submitter, group reparent `c1 -> c2`, group delete, carry via `INSERT ... ON CONFLICT DO UPDATE`
  (fresh + conflict update), rejected `ON CONFLICT DO NOTHING`, legacy bridge with stale payload
  (participant recomputed, spectator 0 rows), unrelated updates on `campaigns`/`run_groups`/
  `campaign_tasks` queueing 0 pending/0 markers, Unicode `sha256` parity (`üser-α-🚀`,
  `0400492c56a900f5`), multi-row `INSERT` + `COPY FROM STDIN`, savepoint rollback/release + full
  rollback, end + benchmark withdraw/republish, `campaigns` delete with pre-repair stored extra
  row, and `users` delete with pre-repair stored extra row.
- **ADR-0054 4-pass order & concurrency (30/30 races + negative control):**
  On the real four-pass stack with `STA-868A` pass 3 installed (`real_pass3=True`), forward and
  reverse source orders with interleaved named `SET CONSTRAINTS` validators kept pass 4 strictly
  last (`pass1:campaign_keys` / `pass1:stored_page_flags` -> `pass2:stored_dataset_rounds` ->
  `pass3:run_group_revisions` -> `pass4:campaign_viewers`). Negative reverse-order control
  deadlocked (`40P01`). All 30 concurrent race schedules (15 pairs × AB/BA: `launch/launch`,
  `shrink/launch`, `release/grant`, `opposite-pairs`, `claim/expiry`, `carry/failed-start`,
  `release/delete`, `shrink/delete`, `follow/benchmark`, `carry/library`, `credit/user`
  RESTRICT/FK rejections, `claim/end`, `follow/cancel` with stale legacy upsert, `repair/grant`,
  `repair/delete`) confirmed contention (`waited=True` in 30/30), **0/30** `40P01` deadlocks,
  `(0, 0, 0)` parity, and `0/0` pending/marker residue.
- **Write-cost benchmark (25 warm interleaved base/branch repeats, no `TRUNCATE` in loop; target
  `<= +10%` median on no-op writes):**
  - Initial run (`859b4c2e1f0a -> 1024a7c3e9b1`, `uptime` load `3.09` before and after):
    - `campaign_tasks` state/reward (200 rows, same contributor): `3.2109 -> 3.2936 ms`
      (`+2.57%`, `+24 B` WAL)
    - `run_groups` `cancel_requested_at` (100 rows): `5.5332 -> 5.6672 ms`
      (`+2.42%`, `-8 B` WAL)
    - `campaigns` `finished_count`/`updated_at` (50 rows): `0.4461 -> 0.5128 ms`
      (`+14.95%`, `+67 µs`, `+16 B` WAL)
  - Quiet rerun per write-cost ruling (`uptime` load `1.33` pre-init, `1.37` before, `1.42` after;
    within target, so the uniform statement-level transition-table triggers stand as designed):
    - `campaign_tasks` state/reward (200 rows, same contributor): `3.1915 -> 3.2827 ms`
      (**`+2.86%`**, `+0 B` WAL)
    - `run_groups` `cancel_requested_at` (100 rows): `5.6291 -> 5.8456 ms`
      (**`+3.85%`**, `-24 B` WAL)
    - `campaigns` `finished_count`/`updated_at` (50 rows): `0.5212 -> 0.5552 ms`
      (**`+6.52%`**, `+34 µs`, `+16 B` WAL)
    - Queued writes and pass-4 commit settle (quiet run): `campaign_tasks` claim (50 rows, 10
      pairs) `1.2492 -> 1.9097 ms` (`+0.0660 ms/pair`, `+659 B/pair` WAL); `campaign_tasks`
      reassign (50 rows, 20 pairs) `0.5641 -> 1.3853 ms` (`+0.0411 ms/pair`, `+519 B/pair` WAL);
      `run_groups` attach (20 rows, 10 pairs) `1.4296 -> 2.1746 ms` (`+0.0745 ms/pair`,
      `+782 B/pair` WAL); standalone pass-4 settle (10 pairs) `0.5752 ms` median (`min 0.4797`,
      `max 0.7204`, `3,888 B` WAL / `~0.0575 ms/pair`, `~389 B/pair`).
  - Rebased-head `board ran` run on `f724bd346` (`2af575335cb5 -> 1024a7c3e9b1`,
    `STA-1024-A-20261216T192627872518Z.log`, `uptime` load `2.10` before, `2.09` after):
    - `campaign_tasks` state/reward (200 rows, same contributor): `3.5945 -> 3.6231 ms`
      (`+0.80%`, `+0 B` WAL)
    - `run_groups` `cancel_requested_at` (100 rows): `5.7755 -> 5.8821 ms`
      (`+1.85%`, `-24 B` WAL)
    - `campaigns` `finished_count`/`updated_at` (50 rows): `0.6089 -> 0.6638 ms`
      (`+9.02%`, `+16 B` WAL)
    - Queued writes and pass-4 commit settle (`f724bd346` run): `campaign_tasks` claim (50 rows,
      10 pairs) `1.1911 -> 1.8042 ms` (`+0.0613 ms/pair`, `+682 B/pair` WAL); `campaign_tasks`
      reassign (50 rows, 20 pairs) `0.5656 -> 1.2675 ms` (`+0.0351 ms/pair`, `+518 B/pair` WAL);
      `run_groups` attach (20 rows, 10 pairs) `1.3536 -> 2.0001 ms` (`+0.0647 ms/pair`,
      `+782 B/pair` WAL); standalone pass-4 settle (10 pairs) `0.5108 ms` median (`min 0.4566`,
      `max 0.7652`, `3,888 B` WAL / `~0.0511 ms/pair`, `~389 B/pair`).

## Consequences

- Ships as one standalone migration release ahead of Slice B (`STA-1024-B` resumable repair +
  two-way audit) and Slice C (`STA-1024-C` web empty-viewer REST fallback removal).
- No backfill DML runs inside the migration, so upgrade holds only brief metadata locks under
  `env.py`'s `bound_lock_waits` (2 s `lock_timeout`).
- Pre-existing historical drift in `campaign_viewers` remains until Slice B repair runs in
  production and replicates to Zero. Slice C trusts a complete empty viewer list, so it must not
  merge until the production repair and a zero-difference audit are complete.
- No timers, caps, polling, or Zero publication changes are added.
