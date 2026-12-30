---
type: adr
title: "ADR-0125: Authorized Analyze board grants for non-public and proof-failed benchmarks"
description: "Store per-audience Analyze board grants and non-grant outcomes in additive composite-key tables (analyze_board_grants, analyze_board_states) settled in ADR-0054 pass five, covering the owner, administrators, direct shares and shared organizations."
resource: "services/api/src/ge_api/services/authorized_analyze_grants.py"
tags: [adr, database, postgres, triggers, locking, analyze, zero]
status: stable
timestamp: "2026-12-30"
sources:
  - "services/api/src/ge_api/db/tables/analyze_stats.py"
  - "services/api/src/ge_api/services/authorized_analyze_grants.py"
  - "services/api/src/ge_api/services/board_keys.py"
  - "services/api/src/ge_api/services/public_analyze_inputs.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/routers/datasets.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/migrations/versions/20261230_authorized_analyze_board_grants.py"
  - "services/api/migrations/versions/20261230_shared_analyze_grants.py"
  - "services/api/migrations/versions/20261230_dataset_analyze_board_grants.py"
  - "services/api/tests/test_authorized_analyze_grants.py"
  - "services/api/tests/test_authorized_analyze_read.py"
  - "services/api/tests/test_public_analyze_boards.py"
  - "services/zero/src/schema.ts"
  - "services/zero/src/queries.ts"
  - "services/zero/publication.json"
  - "web/src/lib/zero-reads.tsx"
  - "web/src/data/analyze-board.ts"
  - "web/src/components/analyze-board/analyze-board.tsx"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/adrs/adr-0061-public-analyze-boards.md"
  - "okf/adrs/adr-0089-analyze-first-view-parts.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1034"
---

# ADR-0125: Authorized Analyze board grants for non-public and proof-failed benchmarks

## Context

[ADR-0061](adr-0061-public-analyze-boards.md) serves live public custom benchmarks that pass
shared-reader proof through `public_analyze_boards` and `public_analyze_states` under
`audience:signed_in`. Private, shared, organization, archived, and public-proof-failed custom
benchmarks previously computed `/analyze/status` on REST, and non-owner readers also fetched `/analyze`
over REST because `analyze_board_keys` holds keys only for the benchmark owner. Altering the
primary key of `public_analyze_boards` in place would break in-flight tabs and force a full Zero
resync even after `STA-1354`.

## Decision

1. **Additive composite-key tables with zero foreign keys.** Revision `1034a9c2e4f1` adds
   `analyze_board_grants` and `analyze_board_states` with primary key `(board_id, key)`, no
   foreign keys, `priority smallint`, `owner_kind text`, `owner_id uuid`, the selection columns
   (`settings_id`, `group_id`, `partition_id`, `is_default`), and composite selection indexes
   (`ix_analyze_board_grants_selection`, `ix_analyze_board_states_selection`). `owner_kind` and
   `owner_id` allow later dataset Analyze grants without another schema or publication change.
   `public_analyze_boards` and `public_analyze_states` stay unchanged for healthy live public
   boards.
2. **Bounded audience keys and priority order.** PR 1 (`STA-1034-G1`) writes priority `1`
   (`user:<owner_id>`, skipped when `users.is_active` is false) and priority `2`
   (`audience:evidence`, using a fresh admin stand-in) for every live (`deletion_started_at IS
   NULL`) custom benchmark board not granted in `public_analyze_boards`. STA-1034-G3 adds
   priority `3` (`bench:<benchmark_id>`) when a View or Edit share exists and priority `4`
   (`org_member:<org_id>`) when the benchmark belongs to a shared organization and is unarchived.
   Each check uses a fresh contributor with just that read share or membership. Cached trial and
   report statements bind the audience id on each call. A grant requires access to the selected
   board's trials and runs, including any paired judge, with no covered task requiring an alias.
   Grades and reports count according to that audience's access.
3. **Shared selection, eligibility, and intrinsic status computation.**
   `analyze_stats._resolve_benchmark_board` resolves viewer-independent board selection, judge
   pairing, and pending status once per board, while `analyze_stats._authorize_benchmark_board`
   applies `viewer_reads_all` and caches compared task families after the first admitted audience.
   `authorized_analyze_grants.evaluate_resolved_board` and `evaluate_audience_board` share
   per-audience eligibility checks across `board_keys.public_answers` and
   `authorized_analyze_grants.authorized_answers`. `analyze_stats._intrinsic_status` computes
   viewer-independent score flags, marks, and build state once per `(stored.board_id,
   judge.board_id, pending)` pair, and `analyze_stats._status_with_intrinsic` adds per-viewer
   `visible_grades`, `board_judging`, and `board_invented_claims`. `analyze_stats._status` and
   `authorized_answers` call the same helpers so stored and REST statuses match.
4. **Pass-five settlement and selective archive withdrawal.** Revision `1034a9c2e4f1` extends six
   existing `pa_*` functions (`custom_benchmarks`, `tasks`, `run_groups`, `trials`,
   `job_submissions`, `analyses`) to compare ownership and organization columns, installs
   `INSERT`/`UPDATE`/`DELETE`/`TRUNCATE` triggers on five remaining access tables
   (`task_shares`, `custom_benchmark_shares`, `organization_members`, `organizations`, `users`),
   and adds a lock-free `public_analyze_archives(txid, source_id)` table parallel to
   `public_analyze_rebuilds`. In `settle_public_analyze()` under `pg_advisory_xact_lock(1034, 1)`:
   - Full withdrawals (`t.withdraw`, including `deletion_started_at`, `owner_id`, `organization_id`,
     and `visibility`) delete matching rows from `public_analyze_boards`, `public_analyze_states`,
     `analyze_board_grants`, and `analyze_board_states`.
   - A change to `archived_at` withdraws public grants and states. Revision `1034b6d2a8c3`
     removes `org_member:*` grants and waits on the benchmark's own boards
     (`owner_kind = 'benchmark' AND owner_id = ANY(archived_ids)`). Archive alone preserves
     their `user:*`, `bench:*` and `audience:evidence` grants. Other boards watching that
     benchmark lose their grants and states. A simultaneous rebuild creates no wait for the
     withdrawn organization grant.
   - Rebuilds without withdrawal swap deleted `analyze_board_grants` rows into
     `analyze_board_states(waiting=true)` per `(board_id, key)`.
   - `public_analyze_access` bumps on `t.withdraw OR t.rebuilt OR t.archived OR a.added`, and
     board discovery skips `custom_benchmarks.deletion_started_at IS NOT NULL`.
5. **Scoped owner, share, and organization watches + startup backfill.** `public_analyze_inputs.board_inputs`
   covers all `deletion_started_at IS NULL` custom boards and watches `md5('user/' || owner_id)::uuid`,
   per-share `md5('bench_share/' || benchmark_id::text || '/' || owner_id)::uuid` (from
   `origins JOIN custom_benchmark_tasks` and `runs JOIN run_groups`), and `organization_id` (from
   `custom_benchmarks`, `tasks`, `run_groups`, and `job_submissions`) only for boards in
   `grant_boards` (non-public benchmarks, or live public boards holding
   `public_analyze_states(waiting=false)` or rows in `analyze_board_grants`/`analyze_board_states`).
   `pa_custom_benchmark_shares` emits `bench_share/` with `withdraw=false` on `INSERT` and
   `withdraw=true` on `DELETE`/`UPDATE`, so share revocation withdraws only boards owned by the
   revoked recipient that actually reference the shared benchmark. When a live public board first
   fails public proof without those watches, `drain_public_asks` stores
   `public_analyze_states(waiting=false)` and keeps its ask so the next pass registers the
   watches before granting `analyze_board_grants`. Share or membership removal updates the
   affected reader's `users.permissions` at commit. Other holders can keep using the same grant.
   The worker removes the direct grant when it processes the last share's removal.
   At `_public_asks` startup, `seed_missing_authorized_asks` queues a non-deleting custom board
   without a public grant if the admin key or an eligible share or member key has neither a grant
   nor a state. This covers boards the previous worker already answered before deployment.
6. **Zero, REST, and web delivery (`STA-1034-G2`).**
   - `services/zero/src/schema.ts` and `services/zero/publication.json` publish
     `analyze_board_grants` (relating `boardId` and `judgeBoardId` to `analyzeBoardParts`) and
     `analyze_board_states` (no parts relation) without publishing `public_analyze_archives` or
     any private queue/watch table.
   - `services/zero/src/queries.ts` adds `analyzeBoards.grantSelection`, `grantView`, `grantValues`,
     and `grantState` keyed by `(ownerKind, ownerId)` and selection, ordered by
     `(priority asc, key asc).one()`. `authorizedGrantKeys` strips `bench:<ownerId>` and
     `org_member:*` (`MEMBER_KEY`) whenever `ownerKind === 'benchmark'` and `ctx.keys` includes
     `bench_owner:<ownerId>`.
   - `services/api/src/ge_api/services/analyze_stats.py` adds `_authorized_status` and
     `_authorized_document` behind `_public_status`/`_public_document` (skipping public lookup when
     the loaded benchmark row is not live public), applying the identical `_authorized_grant_keys`
     exclusion and `(priority ASC, key ASC) LIMIT 1` order. Pending `public_analyze_asks` returns
     in `_authorized_status` require `include_pending` and a non-deleting benchmark. After owner
     exclusion, `_authorized_grant_audience` accepts the owner's user key, the evidence key, the
     exact share key or the matching organization key on an unarchived benchmark.
   - `web/src/lib/zero-reads.tsx` (`useZeroAnalyzeGrant`, `grantSelection`, `useZeroLaterParts`
     `"authorized"` channel), `web/src/data/analyze-board.ts` (`include_pending=true` for all custom
     benchmarks), and `web/src/components/analyze-board/analyze-board.tsx` read `public_*` first on
     live public benchmarks (`source.shared`) and enable `grant*` on non-public custom benchmarks or
     whenever the public channel settles without a grant or `waiting=true` (keeping `grantView`/
     `grantState` mounted across proof-failed public rebuilds when pass five deletes
     `public_analyze_states(waiting=false)`).
7. **Dataset Analyze boards (`STA-1034-G4`, `owner_kind = 'dataset'`, zero publication changes).**
   - Revision `1034d4a7c8b2` installs rebuild statement triggers (`INSERT`/`UPDATE`/`DELETE`/
     `TRUNCATE`) on `analyze_dataset_stats`, `analyze_dataset_judge_stats`, and
     `analyze_dataset_model_stats`, expands `pa_leaderboard_groups` (emitting per-group
     `md5(dataset_id || '/' || group_id)` and, for public groups, `md5('dataset_auto/' || dataset_id)`
     so custom-group edits never withdraw public dataset boards), `pa_leaderboard_model_settings`
     (`dataset_id, created_by`), `pa_canonical_dataset_publications` (`DELETE` withdraws), and
     `pa_canonical_dataset_tasks` (`DELETE` withdraws `dataset_auto`), adds dataset board discovery
     to `settle_public_analyze()`, and seeds asks for existing published dataset boards.
   - `public_analyze_inputs.board_inputs`, `authorized_analyze_grants._dataset_authorized_answers`,
     `authorized_analyze_grants._SEED_MISSING_ASKS`, and `board_keys._versions` write `owner_kind =
     'dataset'` grants and non-grant outcomes: priority `2` (`audience:evidence`) and priority `5`
     (`audience:signed_in`) for public and automatic dataset groups/setups, and priority `1`
     (`user:<creator>`) alone for custom dataset groups/setups whose creator is active. Setup grants
     enforce `viewer_sees_every_task` alongside `trial_set_readable` and `_hidden_tasks`, matching
     `zero_readable_boards`.
   - `analyze_stats.read_dataset_status`, `read_dataset_stats`, and `routers/datasets.py` check
     `analyze_board_grants` / `analyze_board_states` with `owner_kind = 'dataset'` in `(priority
     ASC, key ASC)` order and support `include_pending=true` (checking `readable_group` / setup
     ownership before reading `public_analyze_asks` so non-creators never see pending for another
     user's custom group). `useZeroAnalyzeGrant`, `useAnalyzeBoardStatus`, and `boardJson` enable
     `grant*` and `include_pending=true` for `source.kind === "dataset"` without opening `public_*`
     or changing `STA-967` default dataset Standard group selection.

## Rollout boundary

- PR 1 (`STA-1034-G1`) shipped the database schema, triggers, and worker writer without modifying
  Zero's publication or browser reads.
- PR 2 (`STA-1034-G2`) adds `analyze_board_grants` and `analyze_board_states` to Zero's publication
  (additive in-place via [ADR-0123](adr-0123-add-to-live-sync-in-place.md)), exposes
  `analyzeBoards.grant*`, wires REST compatibility reads, and enables browser delivery for owners
  and admins on non-public and proof-failed custom benchmarks.
- PR 3 (`STA-1034-G3`) corrects the archive comparisons before the worker writes share and
  organization grants. It uses the existing Zero queries and publication.
- PR 4 (`STA-1034-G4`) completes dataset Analyze board delivery (`owner_kind = 'dataset'`) across
  pass-five triggers, worker grants, REST compatibility, and web reads with zero Zero publication
  changes.
