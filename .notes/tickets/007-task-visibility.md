---
id: 007
title: Task visibility (D17) — private by default, enforced in the query layer
spec: "D17, §7.1 'Visibility', §6.2"
depends_on: []
estimate: M
---

## Context
D17 says nothing a contributor authors is visible to another contributor until they choose
it, with an explicit ladder: `private → shared → collaborative → rfq_submitted →
benchmark | listed`. What exists today is a two-case rule derived from review state —
`Task.state == ACCEPTED`, or you are the contributor, or you are admin
(`services/api/src/ge_api/routers/tasks.py:65`). That conflates "reviewed" with "visible",
has no way to share with a named user, and defaults an unreviewed task to visible-to-author
only by accident of the review lifecycle rather than by design.

## Scope
In:
- `tasks.visibility` column, `pg_enum`, `NOT NULL`, server default `private`, indexed.
  Values per D17: `private`, `shared`, `collaborative`, `rfq_submitted`, `benchmark`,
  `listed`.
- `task_shares(task_id, user_id, can_edit, granted_by, granted_at)` — category B, normalized,
  real FKs. `collaborative` is `can_edit = true` on the share rows; do not model editability
  as a second enum.
- One reusable visibility predicate (e.g. `ge_api.services.visibility.visible_to(principal)`)
  returning a SQLAlchemy expression, applied in `list_tasks`, `get_task`, `list_versions`,
  and any other read path that returns tasks. Enforcement lives in the query layer so a
  missing UI filter cannot leak a draft.
- Two rules that are easy to get wrong and must be tested: a fork inherits `private`
  regardless of parent (see 008), and promotion to `benchmark` or `listed` is a review
  outcome — no route may let a user set those two values directly.
- The imported apex corpus is set to `benchmark` (it is meant to be browsable, §8.5), not
  left `private`, as part of the migration.

Not in:
- Sharing UI in `web/`. API + enforcement only this wave.
- Collapsing `state` and `visibility`. They are different axes; the review pipeline stays
  `ReviewState`.

## Acceptance
```
uv run pytest services/api/tests/ -q -k visibility
```
must include, all passing:
- `test_new_task_defaults_to_private` — a task inserted with no visibility reads back `private`.
- `test_other_contributor_gets_404_for_private_task` — GET by a second contributor returns
  404 (not 403 — existence must not leak), and the task does not appear in their `list_tasks`.
- `test_shared_user_sees_task_but_cannot_edit` and `test_collaborative_user_can_edit`.
- `test_benchmark_visibility_is_not_user_settable` — a PATCH/POST attempting to set
  `benchmark` or `listed` is rejected with 4xx.
- `test_admin_sees_everything`.

And a leak canary that must fail loudly if a new read path forgets the predicate:
`test_every_task_read_route_applies_visibility` — enumerate the routes in
`routers/tasks.py` that return `TaskRead`/`TaskDetail` and assert each is covered.

## Notes
- Table: `services/api/src/ge_api/db/tables/tasks.py:35`. Enum helper: `pg_enum` in
  `ge_api/db/base.py`. Migration head is `e7a2c8b41f36`
  (`services/api/migrations/versions/20260817_2130_environment_images.py`).
- Precedent for enforcing an invariant in the database rather than a route:
  `LISTING_PROVENANCE_TRIGGER` (`tasks.py:~175`). If "benchmark/listed only via review"
  can be expressed as a constraint or trigger, prefer that over route-level checks.
- Principal shape: `packages/ge-core/src/ge_core/ports/identity.py` (`Principal`,
  `is_admin`, `role`).
- 480 imported rows currently exist at `provenance = benchmark_reference` — the migration
  must set their visibility explicitly rather than relying on the column default.

## Review

Implemented with 008 in one migration (`007a1b2c3d4e`,
`20260817_2200_007_task_visibility_and_lineage.py`). 33 tests in
`services/api/tests/test_task_visibility.py`; full suite 624 passed.

### Where this ticket was wrong, and what was done instead

1. **The backfill target — resolved by the principal, twice.** The ticket says
   set the imported corpus to `benchmark`; R1 read literally says the 294 rows
   backfill to `private`. I first implemented R1 literally and flagged the
   conflict. The principal then rescoped it (2026-08-17): *"I was referring to
   individual tasks, which is when we have user ids and stuff. Everything now
   is public. Users' MCPs private until they make them public."*

   **The clarified rule, which is what is implemented:**

   - **Private-by-default is scoped to user-authored content, and only once
     user identity exists.** Before accounts there is one dev principal and no
     owner to be private *from*, so the tier is meaningless, not merely
     unused.
   - **Benchmark tasks are public by provenance** (R25). All 294 rows are
     `provenance = benchmark_reference`, so R25 governs them.
   - **Components and MCPs are private until published** *and* clear security
     review (R2, R28). Unchanged by this, and the reason the private tier must
     not be weakened.

   The backfill and the INSERT-time trigger clause now say the same thing —
   benchmark provenance implies public, at backfill and at insert, one rule
   rather than two that disagree for a release. Landed in `eed9b37`; all 294
   rows verified `benchmark`.

2. **"480 imported rows" (line 67) is wrong; there are 294.** Confirmed against
   the live database. 480 is the corpus size, not the row count.

3. **The leak canary as specified would have missed the leak that existed.**
   The ticket scopes it to `routers/tasks.py`. Two task-returning read paths
   live elsewhere, and one was wide open: `GET /bundles/{digest}` did
   `del principal` and handed a full `TaskRead` to any contributor holding a
   digest. `test_every_task_read_route_applies_visibility` therefore
   introspects `app.routes` for task-bearing response models across the whole
   app, and is paired with a behavioural probe
   (`test_canary_would_catch_an_unfiltered_route`) because a structural check
   cannot catch a route that imports the predicate and forgets to apply it to
   the `count()`.

4. **`test_collaborative_user_can_edit` had nothing to call, as predicted.**
   There is no task-edit route — edits happen by re-ingesting a bundle, keyed
   on `contributor_id`. Asserted against `services.visibility.may_edit`
   instead, and said so in the test. **The first edit route must call it**;
   nothing enforces that yet.

5. **`list_versions` was the largest existing leak** and the ticket mentions
   the route without saying so. It filtered on nothing at all.

### Decisions worth disagreeing with on purpose

- **`benchmark` is public regardless of `state`; `listed` is the only value
  that ANDs with it.** The imported corpus never travels the review pipeline,
  so gating it on `accepted` would hide the whole task explorer behind 480
  review transitions nobody will run. R1's "ANDs with task state" is honoured
  at the one junction where state genuinely means something.
- **A share grant does not move visibility.** Granting and publishing are
  separate acts, so a share row cannot widen a private task by itself. Tested.
- **Three unsettable values, not one.** `rfq_submitted` joins `benchmark` and
  `listed` (schema.md Q7.3 option A) — one rule, one trigger, no later enum
  migration.
- **Admins may not set `benchmark` either.** The rule is about the value being
  forgeable, not about the caller's power.
- **Shares key on `task_id`, which is a version, so a new version drops every
  share.** Asserted by `test_share_does_not_survive_a_new_version` rather than
  left to be discovered. If judged wrong it is a change to the share service,
  not the schema.

### Not fixed / carried forward

- **`can_edit` is enforced nowhere in a route this wave.** `may_edit` exists,
  is tested, and has no caller. Live gap until an edit route lands.
- **`GET /review/submissions/{id}` embeds a `TaskRead` and deliberately skips
  the predicate**, gated on submission ownership / `CAN_REVIEW` instead —
  reviewing is not browsing, and filtering it would empty the review queue now
  that every task is private by default. Recorded as a declared exception in
  the canary rather than omitted from it.
- **No RLS.** The app connects as the table owner, which bypasses RLS without
  `FORCE ROW LEVEL SECURITY`, and it would need per-request `SET LOCAL` on a
  pooled asyncpg connection. Not this wave.
- **Alembic: `down_revision` is `009a1b2c3d4e`, not the pre-wave head.** All
  agents share one working tree (no worktrees), so leaving every migration on
  `e7a2c8b41f36` produced N heads and `test_exactly_one_alembic_head` went red
  for everyone. Applied the documented convention (merge order 009 → 007 →
  017). Also rebased 012's `down_revision` onto 007 — one line, in another
  ticket's file, because otherwise no suite in the repo could run. Nothing in
  this migration depends on 009's or 012's columns, so it reorders freely.
- **`services/api/openapi.json` regenerated** and necessarily includes 009's
  and 012's concurrent route changes, because the tree is shared.
- **Frontend types are not regenerated.** `TaskRead` gained two fields and four
  routes were added; nothing in this wave owns `web/`.

### Forward compatibility — the private-by-default switch

The principal asked that public-to-private become **one flip** when auth lands
rather than a migration plus a rewrite of every query. It is.

**The one place the switch lives:**

```
packages/ge-core/src/ge_core/models/task.py
    def default_visibility_for_new_tasks() -> TaskVisibility
```

Everything else points at it. P4 should not need to read further than that
function.

**How it is wired, and why each piece is where it is:**

1. **One function, referenced once.** It is the Python-side `default` on
   `Task.visibility` (`db/tables/tasks.py`), so every task created through the
   ORM gets its initial visibility from it — no ingest path, importer, or
   future authoring route knows the rule or has to remember to apply it. Not a
   literal per call site, and not a column default that would need a migration
   to move.

2. **The condition is the auth backend, which already exists.**
   `identity.backend` is `dev_header | oidc` in `ge_core.config` — the same
   switch that turns on real user ids. `dev_header` yields public, `oidc`
   yields `private`. **P4 does not have to find the function: turning on OIDC
   turns on private-by-default in the same act**, because R1 and R25 are one
   rule read at two points in time. `identity.default_task_visibility`
   overrides both directions for an operator who wants the post-auth behaviour
   early or the pre-auth behaviour late.

3. **Two defaults, doing different jobs.** The Python-side default is the
   switch. The column's `server_default` stays `private` and is deliberately
   *not* the switch — it is the floor for writes that never touch the ORM (a
   migration, a fixture, a `psql` insert), where the safe answer is the
   narrowest one. **A raw INSERT can only ever under-share.**

4. **The enum is already complete.** All six D17 rungs exist today though only
   the public path is exercised. Adding a value later is a migration; carrying
   an unused one is free.

5. **Enforcement was written as if identity already exists.** `visible_to`
   takes a `Principal` and asks "what may *this* principal see" — it never
   asks "is auth on". So P4 changes *who the principal is*, not *how visibility
   is enforced*, which is exactly the trap the P4 harvest found for the
   dev-header identity leak. Nothing in the query layer needs to change.

**The evidence, not the promise.** Four tests, and they fail loudly if someone
hardcodes public anywhere on the creation path:

- `test_default_visibility_switches_with_user_identity` — flips the switch,
  asserts a newly created task is invisible to a second principal over real
  HTTP, flips it back. A switch that only moves one way is not a switch.
- `test_the_switch_is_derived_from_the_auth_backend` — with no override, OIDC
  alone yields `private`. This is the half that makes P4 automatic.
- `test_orm_created_task_is_public_before_auth` — asserts today's behaviour
  against the real default rather than a literal, so it starts failing the
  moment the switch is flipped.
- `test_every_ladder_rung_exists_before_it_is_used` — the enum stays complete.

**What the switch does not govern**, because these are properties of a row
rather than defaults, and so belong to the database:
`provenance = benchmark_reference` is forced public and `forked_from_digest` is
forced private, both by `TASK_VISIBILITY_TRIGGER` at INSERT, regardless of the
setting.

### Gate, recorded

```
$ make check
uv run ruff check .
All checks passed!
uv run ruff format --check .
223 files already formatted
uv run pytest packages services cli -q -m "not docker"
654 passed, 1 skipped, 3 deselected, 1 warning in 21.51s
```

After the R1 rescope and the forward-compatibility switch, the Python half of
`make check` is green at 654. The **web** half (added to the gate by 019 in
`12eb66f`) fails 2 of 148 in `web/src/lib/identity-store.test.ts` —
subscriber-notification and hydration bugs in `web/src/lib/identity-store.ts`,
a file this ticket never touched and unrelated to task visibility. Routed to
019 rather than fixed here.

```
$ uv run pytest services/api/tests/ -q -k visibility
37 passed, 242 deselected in 1.88s

$ uv run pytest services/api/tests/ -q -k lineage
4 passed, 275 deselected in 0.35s
```

Baseline before this ticket was 554 passed with lint red (a committed format
error in 005's `local_storage.py`, since fixed by its own agent). The count is
above 554 + 33 because 005, 009, and 012 landed concurrently in the same tree.

Two suites failed intermittently during verification with
`psycopg.errors.DeadlockDetected` and missing-relation errors at fixture setup,
always in a different test each time and never reproducibly. That is R31's
accepted risk arriving: one shared `ge_test` database, and the suite drops and
recreates schema, so two agents testing in the same second interfere. Each
failure passed on re-run — three consecutive clean runs of `test_migrations.py`
and a clean full suite are the evidence. Worth revisiting now that it has
actually bitten.
