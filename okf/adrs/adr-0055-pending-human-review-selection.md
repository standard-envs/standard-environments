---
type: adr
title: "ADR-0055: Pending human review selection and preparation receipt semantics"
description: "Fix cross-scope human review credit with an internal preparation receipt, recorder scope/family/owner/deployment rechecks, post-lock re-reads, and scope-intersected refusal marks, while establishing the five-slice rollout to FK-free transactional request capture that takes no deferred settle pass."
resource: "services/worker/src/ge_worker/human_reviews.py"
tags: [adr, database, postgres, human-review, worker, locking]
status: stable
timestamp: "2026-12-16"
sources:
  - "services/worker/src/ge_worker/human_reviews.py"
  - "services/api/src/ge_api/services/human_review_preparation.py"
  - "services/api/src/ge_api/services/human_review_access.py"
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
  [ADR-0054](adr-0054-deferred-settlement-lock-order.md)'s four-pass commit settlement order
  (campaign keys and legacy stored-page flags -> stored dataset rounds -> custom benchmark
  run-group revisions -> terminal campaign viewers). Capture touches no shared target of those
  stages, and worker expansion runs after commit in its own transaction, reading sources without
  locking them and writing private work only.
- Existing `#4016` review keys (`review_family_key`, `review_benchmark_key`, and scope locks in
  `human_review_access.py`) remain unchanged on writers, archives, share changes, and deletions.
- The full selector remains active until recovery, shadow expansion, and route fencing are verified
  and both idle plans are measured (`STA-859E`).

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

### 3. Five-slice rollout and boundaries deferred past Slice A

- **Slice A (`STA-859A`, this ADR):** Receipt, recorder recheck, post-lock re-read, and refusal
  semantics; no migration.
- **Slice B (`STA-859B`, planned):** Private FK-free request/recipient tables, trigger registry,
  route/claim tokens, and one additive migration in its own release.
- **Slice C (`STA-859C`, planned):** Review request resolver, resumable seed, and shadow expansion
  with full selector retained.
- **Slice D (`STA-859D`, planned):** Terminal lock/route fence (`A -> B -> A`), exact observed-ID
  acknowledgement, and claim-guarded failure resets.
- **Slice E (`STA-859E`, planned):** Bounded idle probe cutover after old workers drain and shadow
  parity and idle plans are verified.

Slice A fixes the observed post-claim cross-scope credit, mid-render equal-digest scope write,
post-lock stale selection, empty-read credit, and refusal-list scope bypass. It does not close
narrow post-record/pre-mark pin removals, `A -> B -> A` route generation loops, or idle scan loops;
those belong to Slices B–E.

## Real-schema verification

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

## Consequences

- `G` moving from `Kp` to `Ks` after claim can no longer stamp `H` in `Kp`, with or without an
  earlier refusal; `H` stays due and settles on the next pass.
- An equal `inventory_digest` under a changed scope or family refuses with `HumanReviewConflict`
  instead of writing into the stale scope.
- Refusal-only marks stay inside the original scope and cannot stamp a refused group that moved to
  a shared scope.
- Idle reconcile keeps its single bounded query and zero commits; no timer, cap, or migration is
  added.
