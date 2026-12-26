---
type: adr
title: "ADR-0055: Pending human review selection and preparation receipt semantics"
description: "Fix cross-scope human review credit with an internal preparation receipt, recorder scope/family/owner/deployment rechecks, post-lock re-reads, and scope-intersected refusal marks, while establishing the five-slice rollout to FK-free transactional request capture that takes no deferred settle pass."
resource: "services/worker/src/ge_worker/human_reviews.py"
tags: [adr, database, postgres, human-review, worker, locking]
status: stable
timestamp: "2026-12-17"
sources:
  - "services/worker/src/ge_worker/human_reviews.py"
  - "services/api/src/ge_api/services/human_review_preparation.py"
  - "services/api/src/ge_api/services/human_review_access.py"
  - "services/api/src/ge_api/services/human_review_capture.py"
  - "services/api/src/ge_api/services/human_review_requests.py"
  - "services/api/src/ge_api/db/tables/human_reviews.py"
  - "services/api/src/ge_api/db/tables/jobs.py"
  - "services/api/src/ge_api/db/tables/run_groups.py"
  - "services/api/migrations/versions/20261216_human_review_capture.py"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/architectures/repository-human-review.md"
links:
  - "https://linear.app/standard-environments/issue/STA-859"
---

# ADR-0055: Pending human review selection and preparation receipt semantics

The worker reconcile sweep (`services/worker/src/ge_worker/human_reviews.py`) selects pending human
review tasks by joining `run_group_tasks` (through `ix_run_group_tasks_reviewed`), `run_groups`,
and `human_review_collections`. Even when zero candidates are due, the selector scans `run_groups`
and probes `human_review_collections` (`STA-859`).

While investigating [STA-859](https://linear.app/standard-environments/issue/STA-859), code review
and an isolated PostgreSQL 18.7 replay (`STA-859` comment `6d0ecfb6`) exposed a correctness bug in
the existing claim-and-mark path: when two due groups (`G` and `H`) share a private scope (`Kp`),
and `G` loses its last draft pin after claim so it moves to the shared scope (`Ks`), preparing `G`
resolves and writes `Ks` while the worker still marks `Kp` prepared and stamps `H` without ever
preparing `Kp`. Three related gaps existed in the same path:

1. `prepare_reviews` computed `scope_key()`, task family, and deployment membership in the initial
   `FOR UPDATE OF run_group_tasks SKIP LOCKED` snapshot without re-reading locked rows in a fresh
   statement.
2. `_record_preparation` discarded the re-read scope (`_, contract_task, _, identity = await _inventory(...)`)
   and compared only `inventory_digest`, which omits `scope.key`. A group whose scope changed
   mid-render with identical slots could commit a round into the old scope.
3. `_mark_prepared` used `RunGroupTask.group_id.in_(refused or groups)`, replacing the
   `scope_key() == key` filter whenever `refused` was non-empty, and `_prepare_scope` had no
   internal receipt proving which scope, family, owners, or deployment a preparation settled.

## Decision

### 1. Planned capture architecture: fresh FK-free transactional requests with no deferred settle

Pending human review capture (planned across slices `STA-859B`–`STA-859E`) will append fresh,
private, identity-keyed request rows in the source statement's transaction with:

- No foreign key to parent application rows, no cross-transaction conflict target, no upsert by
  task family, no `UPDATE` back to `run_group_tasks`, and no advisory lock during capture.
- **No deferred settlement trigger pass.** Review request capture takes **no pass** in
  [ADR-0054](adr-0054-deferred-settlement-lock-order.md)'s commit settlement order. Capture touches no shared target of those
  stages, and worker expansion runs after commit in its own transaction, reading sources without
  locking them and writing private work only.
- Existing `#4016` review keys (`review_family_key`, `review_benchmark_key`, and scope locks in
  `human_review_access.py`) remain unchanged on writers, archives, share changes, and deletions.
- The full selector stays for every pass that is not idle. Slice E ends an idle pass in one
  probe ahead of it (§7). Release QA of live picks, claims and paging under active load was
  still open at `STA-859` comment `cee2bf55`, so that remains a prerequisite not yet met.

### 2. Slice A (`STA-859A`): internal receipt, recorder scope recheck, post-lock re-read, and refusal semantics

Slice A deploys independently with **no database migration** and keeps the full selector and public
HTTP contract (`HumanReviewRead` and `prepare_human_review`) unchanged:

1. **Post-lock fresh re-read (`prepare_reviews`):** When the idle probe returns zero rows, it still
   exits after one bounded statement with zero commits. When rows are locked with
   `FOR UPDATE OF run_group_tasks SKIP LOCKED`, `prepare_reviews` runs one fresh `SELECT` in the
   same transaction over those locked `(group_id, task_id)` pairs checking `review_snapshot IS NOT NULL`
   and `deployed`. Rows are kept in original pick order only when `(submitted_by, scope_key, org, name)`
   and deployment membership match; changed rows stay pending without advancing
   `review_last_attempted_at`. If every locked row changed, `prepare_reviews` returns `0` without
   committing.
2. **Internal preparation receipt (`human_review_preparation.py`):**
   `HumanReviewPreparationReceipt(read, scope_key, family, covered_owners, inventory_digest, owner_deployments)`
   is returned by `prepare_human_review_with_receipt` on every successful exit (empty inventory,
   fast unchanged, locked unchanged, no-op update, and written round). `prepare_human_review`
   delegates to it and returns `.read`, leaving HTTP and existing callers unchanged.
3. **Recorder recheck before writing (`_record_preparation`):** Under `_lock_scope`, the recorder
   re-reads `current_family = await _task_family(session, task_id)` and keeps
   `current_scope, contract_task, current_rows, identity = await _inventory(session, group, task_id)`.
   It raises `HumanReviewConflict` before writing if `current_scope != scope`,
   `current_family != family`, `identity != prepared.identity`,
   `covered_owners != prepared.covered_owners`, or
   `owner_deployments != prepared.owner_deployments`. The `inventory_digest` hash formula stays
   unchanged so existing `human_review_collections` rows do not churn.
4. **Receipt validation and refusal semantics (`_prepare_scope`, `_mark_prepared`):**
   - Every attempt — both initial selected candidates and widened `_other_submitters` alternatives —
     validates its receipt through `_valid_receipt`: `isinstance(..., HumanReviewPreparationReceipt)`,
     `receipt.scope_key == key`, `receipt.family == family`, non-empty `receipt.inventory_digest`,
     `(group_id, task_id) in receipt.covered_owners` (rejecting empty reads so absent owners are
     never credited), and `deployment is None or deployment in receipt.owner_deployments[owner]`.
   - A mismatched, empty, or missing receipt invalidates the **entire mark** for that scope pass,
     including any earlier refusals: `_prepare_scope` skips both `_mark_prepared` and `_mark_due`
     and returns `False`, leaving the original scope's owners retryable on the next pass.
   - On a valid matching receipt, `_mark_prepared` updates `review_prepared_at` only for
     `receipt.covered_owners` whose `owner_deployments` include `deployment` (when set),
     intersected with fresh `scope_key() == key`, `task_versions(family)`,
     `review_snapshot IS NOT NULL`, and `(review_prepared_at IS NOT NULL OR group_id IN seen)`.
   - On an all-refused outcome (every selected and widened submitter raised `HumanReviewReadOnly`
     or `HumanReviewNotFound`, with no mismatch or error), `_mark_prepared` intersects the exact
     attempted refused `(group_id, task_id)` pairs with the same fresh `scope_key() == key`,
     `task_versions(family)`, `review_snapshot IS NOT NULL`, and seen/previously-prepared filters.
     The scope predicate is never replaced by a refused list.
   - Unexpected exceptions (including `HumanReviewConflict`) retain `_mark_due` on the selected
     candidates.

### 3. Slice B (`STA-859B`): private FK-free capture tables, tokens, trigger registry, and additive migration

Slice B ships one additive migration (`859b4c2e1f0a`, `20261216_human_review_capture.py`) **in its
own release** (chained onto `main`'s single Alembic head after PR #4070, PR #4073, and PR #4075)
with **no reader change** (`prepare_reviews()` keeps the full selector until Slice E) and **no
deferred settlement trigger pass**:

1. **Private route and claim tokens (nullable UUIDs, instant metadata-only DDL):**
   - `job_submissions.review_route_token` (`db/tables/jobs.py`): starts `NULL` and is replaced in
     `NEW` by `hr_cap_job_route_token_before_update` (`BEFORE UPDATE FOR EACH ROW WHEN
     (OLD.deployment IS DISTINCT FROM NEW.deployment)` using `gen_random_uuid()`), so `A -> B -> A`
     retags yield distinct generations without a shared counter or overhead on non-retag updates.
   - `run_group_tasks.review_claim_token` (`db/tables/run_groups.py`): nullable per-attempt claim
     token prepared for Slice D atomic claim rotation and failure-reset guards.
2. **Three private FK-free tables (`db/tables/human_reviews.py`, exported in `db/tables/__init__.py`,
   excluded from `services/zero/publication.json`):**
   - `human_review_requests` (`request_id bigint GENERATED ALWAYS AS IDENTITY PK`): append-only raw
     event capture with zero foreign keys, zero conflict target, zero advisory locks, and zero
     cross-table joins.
   - `human_review_recipients` (`recipient_id bigint GENERATED ALWAYS AS IDENTITY PK`): sparse
     independent work items routed per `(deployment, group_id, task_id, scope_key, task_org,
     task_name)` with `source_job_id` and `source_route_token` for atomic retag readdressing and
     Slice D's exact observed-ID acknowledgement (`E`).
   - `human_review_capture_state` (`id boolean PK DEFAULT true CHECK (id)`, `seed_cursor_group_id`,
     `seed_cursor_task_id`, `seed_completed_at`, `updated_at`): 1-row private state following
     `RunListState` (`db/tables/run_list_rows.py`) so Slice C's resumable seed and Slice E's
     readiness check require **zero additional migrations**.
3. **Secondary indexes, each tied to a named Slice C/D/E reader (`RES-859` §3–4):**
   - `ix_human_review_requests_attempt_order (last_attempted_at NULLS FIRST, request_id)` — Slice C
     transfer batch ordering (untouched work ahead of savepoint-deferred failures).
   - `ix_human_review_requests_new_deployment (new_deployment, request_id) WHERE new_deployment IS NOT NULL`
     — Slice E bounded idle probe for raw requests routed to deployment `D`.
   - `ix_human_review_requests_old_deployment (old_deployment, request_id) WHERE old_deployment IS NOT NULL`
     — Slice E bounded idle probe for retag moves leaving deployment `D`.
   - `ix_human_review_requests_unrouted (request_id) WHERE new_deployment IS NULL AND old_deployment IS NULL`
     — Slice E bounded idle probe for global/unrouted raw requests any worker expands.
   - `ix_human_review_recipients_deployment_owner (deployment, group_id, task_id, recipient_id)` —
     Slice E bounded idle probe and Slice C/E active candidate selection for deployment `D`.
   - `ix_human_review_recipients_scope_family (deployment, scope_key, task_org, task_name, recipient_id)`
     — Slice D pre-inventory recipient-ID freeze `E` and standing `artifacts_pending` checks.
   - `ix_human_review_recipients_source_job (source_job_id) WHERE source_job_id IS NOT NULL` —
     Slice C retag transfer readdressing outstanding recipients for a moved job before consuming
     the raw retag request.
4. **Single declarative trigger registry (`services/api/src/ge_api/services/human_review_capture.py`):**
   - One registry renders `capture_sql()` and exact inverse `capture_downgrade_sql()` (`14`
     PL/pgSQL functions all with `SET jit = off`, `27` triggers, `0` `DEFERRABLE` constraint
     triggers — taking **no pass** in
     [ADR-0054](adr-0054-deferred-settlement-lock-order.md)'s commit order). Migration
     `20261216_human_review_capture.py` carries a frozen literal SQL copy of those statements
     (importing nothing from `ge_api.services.human_review_capture`), held equal by
     `test_migration_upgrade_and_downgrade_are_exact_inverses`.
   - Covers all nine source tables across `INSERT`, `UPDATE`, `DELETE`, `COPY`, `ON CONFLICT DO
     UPDATE`, bulk `UPDATE`, and cascades, preserving disappearing parent coordinates from parent
     `OLD` events (`run_groups` scope fields, `tasks` `(org, name)`, `human_review_collections`
     scope/family/pending) without cross-table joins inside child triggers:
     - Hot `UPDATE` paths use `AFTER UPDATE OF <watched columns> FOR EACH ROW WHEN (...)` so
       non-event writes short-circuit in PostgreSQL without entering PL/pgSQL:
       `job_submissions` (`finished_at, deployment, job_id` -> `job_finished`, `job_retagged`,
       `job_removed`; retag never emits `job_finished`), `run_group_tasks`
       (`group_id, ordinal, task_id, task_digest, review_snapshot` -> `owner_contract_changed` /
       re-key, plus dedicated `AFTER UPDATE OF review_prepared_at WHEN (NEW.review_snapshot IS NOT
       NULL AND NEW.review_prepared_at IS NULL)` -> `owner_due_reset` capturing null-watermark
       resets while ignoring attempt-only and positive compatibility stamps), and
       `human_review_collections` (`collection_id, artifacts_pending, scope_key, task_org,
       task_name, task_id` -> `round_changed`; ordinary coverage/state/digest/intended/updated_at
       writes emit zero capture rows).
     - `INSERT` and `DELETE` on those three tables, plus all events on
       `run_group_attempt_executions` (including retained-predecessor `retry_evaluated`),
       `run_group_jobs`, `run_group_attempt_current_executions` (ignoring `updated_at`-only writes),
       `run_groups` (`UPDATE`/`DELETE`), `run_group_task_revisions` (even on non-reviewed tasks),
       and `tasks` (`UPDATE` of `org`/`name` and `DELETE`), run as single-table statement triggers.

For version deletion, [repository human review](../architectures/repository-human-review.md#deletion)
describes which comparisons receive `owner_due_reset` (STA-1511). The separate
`task_removed` request still routes by task family across scopes.

### 4. Slice C (STA-859C) • Expand requests alongside the full selector

Only the full selector claims owners. The reconcile reads its ordered, locked batch,
an independently ordered batch of owners with delivered recipients, and a signal for raw
requests or unfinished seeding in one statement. Both batches use the existing limit.
The shadow read checks current job membership, deployment, scope and family without
locking owners. An owner appears once even when several source IDs target it.
A failed SQL comparison rolls back before the worker runs the full selector alone.
Job completion and startup retry calls bypass shadow work.

The worker releases claim locks before opening a separate transaction for expansion.
One transaction advisory try-lock serializes transfers across deployments. Contention
leaves the queue intact. A fresh read orders requests by last attempt (untouched first)
and ID, skipping locked rows. A savepoint isolates each transfer. A failure retains its
ID and moves it behind untouched work. Committing inserts the independent recipients and
removes exactly the raw requests transferred. A late lower ID remains visible.
This work takes no deferred settlement pass in [ADR-0054](adr-0054-deferred-settlement-lock-order.md).

- Each seed page records reviewed owners as requests and advances the (group, task)
  cursor in the same transaction. Completion means the scan finished. Seed requests may
  still be queued. The resolver compares current inventory with the newest round in its
  scope and checks outstanding finishes, retry decisions, joins and pending files.
  A reconciliation request for mismatched inventory carries no invented historical ID.
- Both launch links and retained executions supply job routes. A captured finish or
  retry survives a newer legacy mark. A retag moves outstanding recipients for that
  job to its current deployment and route token. Its launch deployment still determines
  the comparison. Neither transfer nor seeding reads output files.
- On loss of the last pin, each reviewed family in the moving group reaches both its
  former private peers and its current shared peers. A remaining pin or owner-only
  policy keeps the group private. Group, task and round changes carry old coordinates
  through deletion. Either the first round or a later launch can discover a joiner.
  Each pending round has its own file retry until it clears, moves or disappears.

Read the worker's `human review shadow` log by deployment. `picked` counts the locked
batch before its fresh recheck. `delivered` counts the shadow batch. `backlog` reports
raw work or unfinished seeding. `divergent` compares ordered owner pairs. A partial
transfer, a skipped lock or delivered work awaiting credit can cause a difference.
Slice C gives no recipient credit for legacy marks. Reverting to the previous worker
leaves the private requests and recipients in place.

### 5. Slice D (STA-859D) • Claim outstanding work and credit observed recipients

The full selector stays in service. A review owner is one `(group_id, task_id)` pair.
With no raw requests or unfinished seed, the same statement locks owners due under
the full selector **or** carrying a recipient whose source job runs on this deployment.
The ordered shadow still counts delivered owners separately. If the comparison query
fails, the worker rolls back and uses the full selector alone.

A backlog signal defers the claim. Slice D replaces C's single transfer batch.
After seeding one page, take the greatest visible request ID once. Work forward by ID
through that value with the existing batch size and `FOR UPDATE SKIP LOCKED`.
Each page takes the transaction advisory try-lock and commits separately. Stop on
contention or an empty page. Each ID has its own savepoint. A failed ID keeps its
attempt time and waits for the next pass. Only successful transfers remove exact IDs.
The upper bound expires with the pass. A skipped or late lower ID remains eligible.

Both transfer and virtual selection stream routes in request, owner, job and round
order. Each page opens one cursor per join key. A window over the whole request
and task family finds both sides of a pin move before the first fetch. The worker
keeps the standing reasons for the current source and the last pending round.
Virtual selection alone can collapse equivalent events. A failed route query leaves
those requests pending.

After reaching the end, run the combined pick again. If raw or seed work remains,
or transfer failed, one pooled connection creates temporary tables before starting
a read-only `REPEATABLE READ` snapshot. In that snapshot the worker stages raw
owners, combines them with the full selector and delivered work, and records
eligible identities and route evidence. Only the temporary tables receive writes.
PostgreSQL holds the full candidate set. The worker ends the snapshot before
locking and checks both directions of the route difference for locked owners.
It drops the tables before pool return and invalidates the connection on cleanup
failure. This requires the worker's direct connection to PostgreSQL across commits.

The worker locks distinct candidate owners under
`READ COMMITTED`, ordered by last attempt or group creation, group ID and ordinal,
using the existing `LIMIT 25 FOR UPDATE OF run_group_tasks SKIP LOCKED`. It rechecks
identity, deployment and the snapshot's route evidence. Changed or locked owners
stay pending. Structural transfer also moves previously delivered work to its
owner's current scope and family and removes vanished destinations.

The claim commits a fresh UUID in `run_group_tasks.review_claim_token` with the attempt
time. Before reading inventory the worker saves sibling claim and stamp values, source
routes and exact recipient IDs for this deployment, scope and family. The receipt
covers owners in the current inventory. Each owner's routes include launch links,
retained executions, current pointers and every job's deployment and
`review_route_token`. A retag away and back changes that evidence even when the
stored digest matches. A predecessor's retry can belong to a different deployment
from its replacement.

**Lock order.** Rendering holds no review locks. The recorder takes the existing
shared family and benchmark keys, then the comparison key, including on unchanged
reads. It checks the rendered inventory and routes before writing. It flushes
rounds, samples and event bumps before the terminal checks below. It never locks
owners for credit. Credit runs in a separate transaction after the recorder commits.

1. The mark locks reviewed owners by group and ordinal with `FOR UPDATE NOWAIT`.
   It requires the selected claim UUID and unchanged observed state for each owner.
   A successful receipt must cover the owner. A never-prepared owner must also have
   been seen. After every submitter refuses, only attempted refusals qualify.
   The mark stamps qualifying owners, clears their tokens and locks the observed
   recipient IDs in ascending order with `FOR UPDATE NOWAIT` for deletion.
2. Both transactions then take `FOR SHARE NOWAIT` on jobs by ID, launch links and
   retained executions by primary key, then current pointers by slot. They take
   `FOR KEY SHARE NOWAIT` on existing pins by group and task, including private peers
   whose last pin could disappear. Fresh reads verify routes, scope and family, and
   verify the inventory digest for a successful preparation. These source locks
   precede [ADR-0054](adr-0054-deferred-settlement-lock-order.md)'s
   commit passes. Capture adds no deferred pass.
3. Contention or failed terminal validation rolls back the transaction. A stale
   receipt confers no credit, including for earlier refusals. Only the current
   claim can reset a stamp after preparation fails. Version deletion invalidates
   the claim with its reset. A later finish or the existing reconcile can recover.
   A new link or pin absent at validation leaves a new request. Late IDs, other
   routes and standing file retries survive the mark.

### 6. Five-slice rollout

- **Slice A (`STA-859A`, merged #4074):** Receipt, recorder recheck, post-lock re-read, and refusal
  semantics; no migration.
- **Slice B (`STA-859B`, merged #4082)** installed private capture tables, triggers and
  route and claim tokens in a separate migration release. The reader stayed unchanged.
- **Slice C (`STA-859C`, merged #4089)** added the resolver and resumable seed using
  `human_review_capture_state`. The full selector alone chose claims.
- **Slice D (`STA-859D`)** adds outstanding work, verifies route generations and
  credits observed recipients. It uses the existing token columns without migration.
- **Slice E (`STA-859E`)** ends an idle pass in one probe ahead of the full selector, which keeps
  serving every other pass. It needs no migration (§7).

Before D merges, check the latest Slice C shadow line for `backlog=False` and
`divergent=False` and check for expansion failures since `r20261216-1937`.
This confirms a finished seed and empty raw queue at that snapshot. Compare claim
counts and investigate differences after release. Rolling the worker back to C
preserves capture and outstanding IDs but suspends exact recovery and credit.

### 7. Slice E (`STA-859E`) • End an idle pass in one probe

A reconcile pass (no job ID, not the backlog pass) first sends one statement that answers
idle when no raw request is queued, `seed_completed_at` is set and no recipient waits on
this deployment. One statement is one snapshot, so a request cannot become a recipient
between two checks and be missed by both. Idle rolls back, commits nothing, logs
`human review idle deployment=<name>` and reads no run or round history. Any other answer
runs the unchanged full selector, claim and mark. A probe error rolls back and takes the
plain due pick that a failed shadow read already takes. That pick skips the selector's
shadow and signal arms for that pass, and the pass logs `human review shadow read failed`.
The deployment is a bind parameter.

The probe is its own statement, not a condition inside the selector. A scratch prototype
that gated both selector arms on a recipient test executed in 0.166–0.307 ms, but its custom
plan still took 2.74–3.18 ms to plan. The probe adds no index: its recipient test leads with
`deployment`, the first column of `ix_human_review_recipients_deployment_owner` and
`ix_human_review_recipients_scope_family`. Recipients are a work queue, inserted by a
transfer and deleted by a credit, so the generic plan's extra reads for another deployment's
outstanding recipients (below) are bounded by that queue.

Capture takes no deferred settle pass, and this slice adds none. The probe reads three
private tables, writes nothing, takes no row lock and runs in none of
[ADR-0054](adr-0054-deferred-settlement-lock-order.md)'s four ordered passes. Its raw-request
test is table-wide and is the predicate the selector already used. So this slice reads none
of the three request-routing indexes that Slice B named for a Slice E probe. The `job_id` path, the
backlog snapshot pass, the start-time retry, claim, credit, mark and recovery are unchanged.
A request captured just after the probe says idle waits for the `job_id` path or the next
reconcile, as one captured just after the full selector's read did before this slice; it is
not a new gap.

An idle pass no longer repairs due work that has no capture row. The triggers watch each
input the due pick reads: a job finish, an automatic retry decision, a round's
`artifacts_pending` and a launch joining a round. The capture triggers have no `ENABLE`
clause, so a write made under `session_replication_role = replica` leaves no row and an idle
pass does not repair it. The `job_id` path and any pass that is not idle still do.

Workers that predate Slice D credit no recipients (Slice C above), so recipients they leave
standing keep the probe busy. Those passes run the old idle read and lose no work. Release
`r20261216-2346` is `d43267a25`, the Slice D merge, and five later releases are published
tags (`r20261217-0001` to `r20261217-0546`). That every worker now runs Slice D is taken from
the STA-859E assignment notes. This slice read the tags, not the deploy logs.

## Real-schema verification

### Slice A (`STA-859A`)

Replayed on an isolated migrated PostgreSQL 18.7 cluster (Alembic head `8e0d251960a9`,
`READ COMMITTED`, real `prepare_reviews`, `_prepare_scope`, `_mark_prepared`,
`prepare_human_review_with_receipt`, `_record_preparation`, and local CAS review artifact rendering):

- **C1 post-claim pin removal:** `G` and `H` selected together at `Kp`; `G`'s `RunGroupTaskRevision`
  pin was deleted after claim and before `G` prepared. Pass 1 prepared `Ks` (`ready`) with a
  mismatch warning and returned `0`, leaving `H.review_prepared_at` `NULL` (and `G.review_prepared_at`
  `NULL`). Pass 2 settled both `Ks` and `Kp` (`ready`, 4 frozen `human_review_samples` across the
  two scopes), and pass 3 returned `0`.
- **Equal-digest mid-render scope change:** Deleting `G2`'s draft pin after cohort rendering and
  before `_record_preparation` locked `Kp` raised `HumanReviewConflict`
  (`execution membership changed during preparation; prepare again`) with `0` `human_review_collections`
  rows written.
- **All-refused scope intersection:** On an archived benchmark (`HumanReviewReadOnly` on both `R1`
  and `R2`), moving `R1` out of `Kp` before `_mark_prepared` left `R1.review_prepared_at` `NULL`
  while stamping in-scope `R2`.

### Slice B (`STA-859B`)

Replayed on an isolated migrated PostgreSQL 18.7 cluster (`READ COMMITTED`, `deadlock_timeout=100ms`,
Alembic upgrade to `859b4c2e1f0a`, `downgrade` to `cbb7dcfb00ba`, and re-upgrade):

- **Catalog:** `27` triggers, `14` functions (`14/14` with `jit=off`), `0` `DEFERRABLE` triggers.
- **First-test cases:** retained-predecessor retry (`attempt_number=0` while current is `1`) emitted
  `1` `retry_evaluated`; two retags (`dep-a -> dep-b -> dep-a`) emitted `2` `job_retagged` with
  distinct non-null `review_route_token` values (`NULL -> t1 -> t2`, `t1 != t2`) and `0`
  `job_finished`; unrelated `job_submissions` update (`last_error`, `attempts`) emitted `0` rows
  and preserved `review_route_token`.
- **All nine tables (event and non-event counts):**
  `job_submissions` (`ins_fin=1`, `ins_null=0`, `upd_fin=1`, `upd_noop=0`, `del=1`),
  `run_group_attempt_executions` (`ins_with_retry=2`, `upd_noop=0`, `upd_move=1`, `del=1`),
  `run_group_jobs` (`ins=1`, `upd_noop=0`, `upd_move=1`, `del=1`),
  `run_group_attempt_current_executions` (`ins=1`, `upd_move=1`, `upd_noop=0`, `del=1`),
  `run_group_tasks` (`ins_rev=1`, `stamp_noop=0`, `contract_upd=1`, `due_reset_nonnull=1`,
  `due_reset_already_null=1`, `del_rev=1`),
  `run_groups` (`upd_scope=1`, `upd_noop=0`),
  `run_group_task_revisions` (`ins_nonreviewed=1`, `upd_noop=0`, `upd_rev=1`, `del=1`),
  `human_review_collections` (`ins=1`, `coverage_noop=0`, `upd_pending=1`),
  `tasks` (`upd_name=1`, `upd_noop=0`).
- **Cascades, bulk paths, concurrency, and rollback:** `run_groups` delete emitted `7` rows
  (`group_removed`, `owner_removed`, `pin_removed`, `group_job_removed`, `execution_removed`,
  `current_execution_removed`, `round_removed`, preserving parent `OLD` scope and family fields);
  `tasks` delete with already-null `review_prepared_at = NULL` reset emitted `3` rows
  (`owner_removed`, `owner_due_reset`, `task_removed` preserving `task_org`/`task_name`);
  `COPY` (2 finished, 1 pending) emitted `2` `job_finished`; `ON CONFLICT DO UPDATE` emitted `2`
  (`job_finished`, `job_retagged` with fresh token); bulk `UPDATE` of 5 retags emitted `5`
  `job_retagged` with `5` distinct tokens; `#4016` mixed concurrency (keyed writer + unkeyed
  deleter holding owner `FOR UPDATE`) had `0` `40P01` deadlocks and captured `3` requests
  (`group_removed`, `owner_removed`, `round_created`); `alembic downgrade cbb7dcfb00ba` left `0`
  triggers/functions/tables/columns and `alembic upgrade head` restored all `27` triggers.
- **Write-cost measurements (`859b4c2e1f0a` vs `cbb7dcfb00ba`, isolated PG 18.7):**

  **Before (initial statement-trigger `UPDATE` design, 7 warm repeats, with `TRUNCATE` in loop — breached +10% on zero-capture paths):**

  | Path | Capture rows | WITHOUT median (min–max) | WITH median (min–max) | Delta | WAL median (WITHOUT -> WITH) |
  | --- | ---: | ---: | ---: | ---: | ---: |
  | `125_finish_batch` | 125 | 8.644 ms (8.490–8.849) | 20.069 ms (18.243–43.848) | +132.18% | 151,504 -> 220,720 B (+69,216 B) |
  | `rgt_review_stamp` | 0 | 0.355 ms (0.307–0.552) | 0.753 ms (0.737–0.803) | +112.40% | 152 -> 152 B (+0 B) |
  | `hrc_coverage_write` | 0 | 0.941 ms (0.886–1.089) | 1.401 ms (1.245–1.632) | +48.80% | 456 -> 456 B (+0 B) |

  **After — 7-repeat `board ran` on `c3f37e1a5` (watched-column `AFTER UPDATE OF ... FOR EACH ROW WHEN (...)` on `job_submissions`, `run_group_tasks`, and `human_review_collections`; fresh batches per repeat, no `TRUNCATE` in loop):**

  | Path | Capture rows | WITHOUT median (min–max) | WITH median (min–max) | Delta / per-row cost | WAL median (WITHOUT -> WITH) |
  | --- | ---: | ---: | ---: | ---: | ---: |
  | `125_finish_batch` | 125 | 10.456 ms (10.189–11.005) | 12.098 ms (11.541–12.919) | +15.71% (`+0.0131 ms/row`) | 177,560 -> 220,344 B (+42,784 B; `342.3 B/row`) |
  | `rgt_review_stamp` | 0 | 0.280 ms (0.237–0.328) | 0.310 ms (0.251–0.359) | +10.61% (`+0.030 ms`) | 152 -> 152 B (+0 B) |
  | `hrc_coverage_write` | 0 | 0.831 ms (0.778–0.947) | 0.880 ms (0.806–0.998) | +5.96% | 456 -> 456 B (+0 B) |

  **After — final 25-repeat `board ran` on `c3f37e1a5` (2 warm-ups, 25 warm repeats, same fixture):**

  | Path | Capture rows | WITHOUT median (min–max) | WITH median (min–max) | Delta / per-row cost | WAL median (WITHOUT -> WITH) |
  | --- | ---: | ---: | ---: | ---: | ---: |
  | `125_finish_batch` | 125 | 9.030 ms (7.940–27.809) | 10.264 ms (9.690–11.759) | +13.66% (`+0.0099 ms/row`) | 169,776 -> 215,144 B (+45,368 B; `362.9 B/row`) |
  | `rgt_review_stamp` | 0 | 0.183 ms (0.169–0.290) | 0.214 ms (0.193–0.319) | **+16.40% accepted** (`+30 µs` `WHEN` check on `UPDATE OF review_prepared_at`) | 152 -> 152 B (+0 B) |
  | `hrc_coverage_write` | 0 | 0.731 ms (0.637–0.911) | 0.700 ms (0.657–0.890) | **-4.19%** (<= +10% met) | 456 -> 456 B (+0 B) |

  The `+30 µs` (`+16.40%` on a `0.183 ms` base, `0` capture rows, `+0` WAL B) review-stamp delta is
  explicitly accepted: PostgreSQL evaluates the `WHEN` guard on `UPDATE OF review_prepared_at` in C
  without entering PL/pgSQL or emitting WAL. `hrc_coverage_write` (`-4.19%`) and `125_finish_batch`
  (`+0.0099 ms/row`, `362.9 B/row`) stand as measured.

### Slice C (STA-859C)

The 2026-12-16 replay at 18:40:09 UTC (`184009227250Z`) compared the full selector
from `aeb379184` with `0c39da6b6` on identical fixtures in isolated PostgreSQL 18.7
at schema `868a9c4e2d1f` under READ COMMITTED. Earlier runs used `dfa3a85e6` at
`859b4c2e1f0a` and `04ab7968c` at `868a9c4e2d1f`.

Both join orders found the same owner. Removing a different task's last pin reached
the shared owner and the remaining private peers. An older pending round survived a newer clear
until the older sample's slot disappeared. A lower ID committed late with a finish
equal to the mark. Only the shadow reported that work. Retagging away and back changed
the generation twice. The retained predecessor's retry reached its original job.

With 620 groups and 36 reviewed owners, one on another deployment, idle used one
statement and zero commits. Both plans used the reviewed index. The first idle query took
2.482 ms before and 2.462 ms after. Warm idle times went from 2.196–2.440 to
2.332–2.493 ms (528 to 530 buffer hits, zero WAL bytes). Warm active times rose from
2.243–2.328 to 3.033–3.244 ms (506 to 916 hits, 1,350 WAL bytes each). These times
cover the locking SELECTs and exclude transfer. History reads remain until Slice E.

With owner 1 still raw, the delivered batch began at 2 while both selectors claimed
1–25. Resolving the remaining raw effects alongside delivered work in the replay
accounted for every local owner. After transfer both lists started at 1. With owner 1
locked elsewhere, both selectors claimed 2–26 while the shadow still showed 1–25.
After release all three returned 1–25. These differences are why delivered recipients
alone cannot yet choose claims.

### Slice D (STA-859D)

On 2026-12-16 isolated PostgreSQL 18.7 at schema `1024a7c3e9b1` ran the
`415c3041b` selector and `d5540223f` against 35 local reviewed owners and one
foreign owner. Both seeded idle paths issued one statement and zero commits.
Paired `EXPLAIN (ANALYZE, BUFFERS)` returned zero rows in 1.010 and 0.861 ms
with 92 and 97 hits and zero reads. Both still scanned group and collection
history. Slice E owns the idle change.

With transfer blocked, the oldest owner's late finish predated its stamp. C picked
2–26 and D picked 1–25. Holding owner 1 made both pick 2–26. Moving its stamp
before the finish gave both the same 1–25 for timing, with one request still raw
and 35 recipients delivered. After three warm-up pairs, 26 warm pairs alternated
C first and D first. `uptime` before, at each pair and after reported 2.17, 2.93
and 3.16 for the one-, five- and fifteen-minute loads on the shared host.

| Claim and blocked transfer, excluding preparation | Median ms | Range ms |
| --- | ---: | ---: |
| C | 12.975 | 11.707–17.138 |
| D | 30.9025 | 28.119–41.247 |
| Read-only backlog snapshot within D | 13.096 | 12.088–15.763 |

These measurements predate the change to transfer multiple pages. On an isolated
PostgreSQL 18.7 database with 235 finishes and 940 launch requests on 2026-12-16,
`8f47bf4f7` left 1,150 raw requests per pass. The draft redesign drained all
1,175 in 47 transactions with 123 route queries, taking 2.51, 1.66 and 1.68 s.
With transfer blocked, increasing distinct requests from 1,175 to 4,700 raised
peak traced Python allocations from 4.05 to 10.92 MB before the change and from
2.11 to 2.76 MB in the draft. Resolving that tail still costs database work per
page. At 4,700 requests the untraced draft pass took 1.12 s versus 0.17 s before.
The shared host's one-minute load was 1.83–2.01 before and 4.58–4.65 in the draft.
These are scratch measurements. Production throughput is unknown.

### Slice E (`STA-859E`)

On 2026-12-17 isolated PostgreSQL 18.7 at schema `0f5f56b23476` held 620 run groups, 36
reviewed owners and 24 rounds, with seeding finished and no raw request or recipient. One
recorded run on `35fedaf64` (clean tree) drove the real `_is_idle` and `_claim_reviews`. The
mocked tests fix the statement count, tables, bound deployment, rollback and log line, and
pin the probe's compiled SQL; only this truth table runs its boolean logic against rows.

The probe answered 8 of 8 as expected: idle when seeded with nothing raw and no recipient;
busy for a raw request, for `seed_completed_at` NULL, for no capture-state row and for a
recipient on this deployment; idle with 5,000 recipients all on another deployment, busy for
that other deployment on the same rows, and busy with one more added here. An idle
`_claim_reviews` pass sent one statement that read no history table, returned `[]` with no
expansion and committed zero times; a busy pass sent two, the second reading `run_groups`.

Plans on the same data, runs 4–9 of 9 after three warm-ups, on a shared host (before is the
unchanged full selector an idle pass used to send, after is the probe):

| Recipients on another deployment | Statement | Custom exec ms | Custom plan ms | Generic exec ms | Hits custom / generic |
| ---: | --- | ---: | ---: | ---: | ---: |
| 0 | before | 2.270–2.795 | 3.624–4.839 | 2.154–2.191 | 374 / 374 |
| 0 | after | 0.005–0.007 | 0.034–0.041 | 0.005–0.026 | 1 / 1 |
| 5,000 | before | 4.170–4.230 | 3.375–3.627 | 4.081–4.793 | 790 / 790 |
| 5,000 | after | 0.007–0.009 | 0.034–0.039 | 0.325–0.363 | 3 / 83 |

Before, the statement ran two scans of run groups or collections, three with 5,000 foreign
recipients; after, it ran none. With 5,000 foreign recipients the probe's generic plan read 83
hits against 3 for its custom plan; that cost follows the outstanding queue. The recorded
run shows hit counts, not plan nodes.

Parity ran the unchanged full selector with the probe forced busy (old) against the real
probe then selector (new), with the real capture triggers and the real `expand_requests`.
Nine scenarios picked the same owners in the same order: a finish after the stamp, pending
files on a round, a launch joining a scope with a round, a due reset after a failed
preparation, a retry decision settled after the stamp, a finish then a retag away and back,
pending files then cleared, a crash after the claim (claimed twice, never marked) and three
owners due at once. With the capture trigger off, old picked one owner and new picked none,
so the harness sees a gap when capture is bypassed.

Not exercised: the credit in `_mark_prepared`, the backlog snapshot pass, a request captured
between the probe and the selector, two deployments active at once, and production under
load. The scratch data is not production data.

## Consequences

- `G` moving from `Kp` to `Ks` after claim can no longer stamp `H` in `Kp`, with or without an
  earlier refusal; `H` stays due and settles on the next pass.
- An equal `inventory_digest` under a changed scope or family refuses with `HumanReviewConflict`
  instead of writing into the stale scope.
- Refusal-only marks stay inside the original scope and cannot stamp a refused group that moved to
  a shared scope.
- An idle reconcile sends one probe statement that reads no run or round history, rolls back and
  commits nothing; no timer, cap, or migration is added.
- A pass that is not idle runs the unchanged full selector, so claim order, locks, credit and
  recovery are as in Slice D; a probe error takes the plain due pick, as a failed shadow read does.
