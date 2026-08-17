# Question harvest — schema, visibility, validity gate (007, 008, 009, 010, 017)

Verified against the live database (`psql -U ge -d ge`) and the code, not the ticket text.
Baseline facts everything below rests on:

| fact | value | how checked |
|---|---|---|
| alembic head | `e7a2c8b41f36` (`20260817_2130_environment_images.py`) | `rg down_revision migrations/versions` |
| migration chain | `8e2b3c970659 → 8b8404a34103 → c41f7a9b2d05 → e7a2c8b41f36`, strictly linear, no branch labels | same |
| `tasks` rows | **294**, all `state = draft`, all `provenance = benchmark_reference` | `select state, provenance, count(*) …` |
| `validity_gate_results` rows | 294, `passed = false` for all, `nop_reward` NOT NULL count = 0, `checked_at` NOT NULL count = 0 | `select passed, count(nop_reward), count(checked_at) …` |
| `environment_images` rows | 2 (`apex-agents-env:0.2.0`, `apex-agents-grader:0.2.0`), both `digest_source = local_image_id`, both `registry_host = NULL` | `select * from environment_images` |
| `task_environment_images` rows | **50**, all `role = agent`. No `verifier` rows at all | `select role, count(*) …` |
| `datasets` rows | 1 (`apex-agents/apex-agents`, version `1.0.0`, `task_count = 480`) | `select … from datasets` |
| test harness | `migrated_database` runs **real alembic to head**; `test_schema_matches_models` runs `alembic check` (drift = failure); `test_migration_round_trips` downgrades to base and asserts **zero leftover tables and zero leftover enum types** | `services/api/src/ge_api/testing.py:60`, `services/api/tests/test_migrations.py` |

Two harness facts drive most of what follows. `alembic check` means **no worktree can change a
model without shipping a migration in the same branch** — there is no "schema later" option.
And the round-trip test means **every new enum type needs an explicit `DROP TYPE` in
`downgrade()`**, which is the single most common way a migration in this repo passes locally and
breaks the suite.

---

## Alembic ordering convention (cross-cutting — read first)

Six tickets in the wave add migrations to a linear chain. Note the failure mode precisely,
because it is *not* a git conflict: each ticket writes its own new file, so git merges all six
cleanly. What breaks is alembic's DAG at runtime — six files each carrying
`down_revision = "e7a2c8b41f36"` produce six heads, `alembic upgrade head` fails with
`Multiple head revisions are present`, and every suite in the repo goes red at fixture setup.

Three options considered:

- **A — pre-assigned linear chain.** Reserve both `revision` and `down_revision` for all six
  now. Cheap, but it forces merge order to match the reservation exactly; one ticket landing
  out of order leaves a gap and `upgrade head` fails until its predecessor lands. That couples
  six independent worktrees to a merge sequence, which is the thing worktrees exist to avoid.
- **B — branch and merge.** Everyone branches off `e7a2c8b41f36`; the integrator runs
  `alembic merge` per collision. Correct, but it adds N merge revisions to a chain that is
  currently four files long, and `test_migration_round_trips` (downgrade to `base`) now has to
  traverse a diamond. More surface than this wave earns.
- **C — reserve the id, rebase the parent at merge.** Recommended.

### Recommended convention

1. **Reserved revision ids, assigned now.** Each ticket hardcodes its own — deterministic, so
   one ticket can reference another's revision in a comment before it lands:

   | ticket | `revision` | filename slug |
   |---|---|---|
   | 007 (+008, same migration) | `007a1b2c3d4e` | `007_task_visibility_and_lineage` |
   | 009 | `009a1b2c3d4e` | `009_gate_exceptions` |
   | 017 | `017a1b2c3d4e` | `017_image_origin` |
   | 003 / 005 / 013 (other clusters) | `003…` / `005…` / `013…` | ticket-prefixed |

   Twelve lowercase-hex-shaped chars, prefixed with the ticket number. Alembic does not care
   about the format, and a `grep 007` over `versions/` then answers "who owns this migration".

2. **`down_revision = "e7a2c8b41f36"` in every worktree.** The pre-wave head. This keeps each
   worktree independently runnable — `alembic upgrade head` and the full test suite pass inside
   the worktree with no coordination.

3. **The integrator rewrites exactly one line at merge.** On landing branch N+1, set its
   `down_revision` to the revision that is now head. One line, in a file only that ticket owns,
   so it can never conflict textually. Merge order for this wave: **009 → 007 → 017**, then the
   other clusters. 008 does not get its own migration (see below); 010 needs none.

4. **CI asserts a single head.** `alembic heads` must print exactly one line. This is what makes
   the convention enforced rather than remembered, and it belongs to 019. Until 019 lands, add
   `test_single_alembic_head` to `services/api/tests/test_migrations.py` — but see the ownership
   note there, that file is already contested.

5. **One migration per ticket, maximum.** A ticket needing two schema steps writes one file.

6. **Every new enum drops itself in `downgrade()`.** `_DIGEST_SOURCE.drop(op.get_bind(),
   checkfirst=True)` in `20260817_2130_environment_images.py:186` is the pattern to copy. New
   *values* on an existing enum are deliberately not dropped (same file, line 187 comment).

7. **Data backfills go in the migration that adds the column, not a follow-up.** 007 sets 294
   rows' visibility; 017 sets 2 rows' origin. Both are small enough that a separate backfill
   script would be more moving parts than the problem deserves.

### Which tickets in this cluster actually add a migration

| ticket | migration? | depends on |
|---|---|---|
| 007 | **yes** — new enum `task_visibility`, `tasks.visibility`, new table `task_shares`, backfill 294 rows | `e7a2c8b41f36` |
| 008 | **no** — folds into 007's migration per the ticket's own note (`008:50`) | — |
| 009 | **yes** — three columns on `validity_gate_results`, drop+recreate the `passed` generated column | `e7a2c8b41f36` |
| 010 | **no** — 009 already adds every column it writes; `task_id` is already the PK of `validity_gate_results`, so per-task idempotency is structural | — |
| 017 | **yes** — new enum `image_origin`, column on `environment_images`, nullable FK to `datasets`, backfill 2 rows | `e7a2c8b41f36` |

---

## 007 — Task visibility (D17)

### Blocking questions

**Q7.1 — Does `visibility` replace the state-based rule, or AND with it?** This is the highest-stakes
question in the cluster and it decides what happens to the 294 rows.

Today the rule is `Task.state == ACCEPTED or contributor or admin`
(`services/api/src/ge_api/routers/tasks.py:64-68`). All 294 imported rows are `state = draft`,
so **today they are visible to nobody but an admin**. The ticket says to set them to
`visibility = benchmark` so they are browsable (§8.5).

- **Option A — visibility replaces state entirely.** `visible_to()` reads `visibility` and
  `task_shares` only. Result: the 294 draft rows become world-readable the moment the migration
  runs. Clean single axis, matches §7.1's "enforced in the query layer", and delivers §8.5's
  browsable corpus.
- **Option B — AND both.** A task must be `state = accepted` *and* visibility-permitted.
  Result: the corpus stays invisible until someone runs 294 review transitions, and 007's own
  migration step becomes a no-op. This also silently contradicts the ticket's stated intent.
- **Option C — visibility replaces state, but `benchmark`/`listed` additionally require
  `provenance = benchmark_reference` or an accepted review.**

**Recommendation: A.** The spec is explicit that these are different axes ("Collapsing `state`
and `visibility`" is in 007's Not-in list), and B quietly re-couples them. State the consequence
in the PR outright: *this migration makes 294 previously-admin-only rows readable by every
authenticated principal.* That is intended (§8.5) but it is a visibility change to real rows and
should not arrive as a side effect nobody named.

**Q7.2 — Where does enforcement live: query predicate, RLS, or route guards?**

- **Query predicate** (`visible_to(principal) -> ColumnElement[bool]`, applied in every read
  path). What the spec names; what the ticket names.
- **Postgres RLS.** Attractive on paper, unusable here without extra work: the app connects as
  role `ge`, which **owns** every table, and a table owner bypasses RLS unless
  `ALTER TABLE … FORCE ROW LEVEL SECURITY` is set. It also needs a per-request `SET LOCAL` of
  the principal on a pooled asyncpg connection, which is a whole transaction-scoping discipline
  this codebase does not currently have.
- **Route guards.** Rejected by the spec's own wording and by the `LISTING_PROVENANCE_TRIGGER`
  precedent (`db/tables/tasks.py:170-186`).

**Recommendation: query predicate for read visibility, plus a database trigger for the narrow
"`benchmark`/`listed` only via review" invariant** — mirroring `LISTING_PROVENANCE_TRIGGER`
exactly, since that is the same shape of rule (what may exist in the table, not what a route may
do). No RLS this wave.

**Q7.3 — `rfq_submitted` is a visibility value and also a fact recorded in `rfq_submissions`.
Who writes it?** The ladder in D17 puts `rfq_submitted` between `collaborative` and
`benchmark`, but `rfq_submissions` (with `task_id` FK) already records the same event
relationally. Two places will disagree.

- **Option A** — `rfq_submitted` is set by the RFQ submission service only, never by a user, and
  is derived-but-stored.
- **Option B** — drop `rfq_submitted` from the enum this wave; it is P2 surface (README gap 5
  says submission target selection is deliberately out of scope) and an enum value nothing can
  legally write is a trap.

**Recommendation: A — keep the value for fidelity to D17, but put it on the same
"not user-settable" list as `benchmark` and `listed`.** Three unsettable values, one rule, one
trigger. Cheaper than an enum migration later.

**Q7.4 — Is `task_shares` per task *version* or per task *lineage*?** `tasks` is one row per
version and editing writes a new row. If shares key on `task_id`, then **every edit silently
revokes every share**, because the new version is a different `task_id`. If they key on
`(org, name)`, a share survives edits but there is no FK to hang it on.

- **Option A** — `task_id` FK (what the ticket literally says). Simple, real FK, and shares
  evaporate on every save. For a collaborative-editing feature that is close to fatal.
- **Option B** — `(org, name)` composite, no FK to `tasks`.
- **Option C** — `task_id` FK now, and the share service follows `superseded_by_task_id` forward
  when granting/reading.

**Recommendation: A for the schema (the ticket is right that a real FK matters and `task_id` is
the only one available), with the version-scoping consequence written into the table docstring
and a test named `test_share_does_not_survive_a_new_version` asserting the behaviour explicitly
rather than leaving it to be discovered.** If that behaviour is judged wrong, it is a P1 change
to the share service, not to this schema.

### Assumptions I would otherwise make silently

- **I would assume the visibility enum lives in `ge_core.models.task` as a `StrEnum` named
  `TaskVisibility`, wired through `pg_enum()`.** Every other enum in the schema is derived from a
  `ge_core` StrEnum and `db/base.py:77-88` says retyping labels is banned. *If wrong:* the enum
  ends up defined in the API package and `packages/ge-core` can never express visibility, which
  blocks the CLI and any future worker-side check.
- **I would assume `TaskRead` gains a `visibility` field.** *If wrong:* `mise openapi` output
  changes anyway (new field), and the frontend `web/src/data/hooks.ts` may need regeneration —
  which nothing in this wave currently owns.
- **I would assume the leak canary enumerates routes by introspecting
  `app.routes` for `response_model` in `{TaskRead, TaskDetail, Page[TaskRead]}`, not by reading
  `routers/tasks.py` as text.** The ticket says "enumerate the routes in `routers/tasks.py`",
  which would **miss the two leaks that actually exist outside that file** (see defects).
  *If wrong:* the canary passes while `GET /bundles/{digest}` still hands a full `TaskRead` to
  any contributor.
- **I would assume `list_versions` gets the predicate applied and its `del principal` deleted.**
  It currently filters on nothing at all — `routers/tasks.py:184`. This is the largest existing
  leak and the ticket mentions the route but not that it is presently wide open.
- **I would assume `visible_to()` returns a `ColumnElement[bool]` composed with `sa.or_` /
  `EXISTS (select 1 from task_shares …)`, not a Python-side filter after fetch.** *If wrong:*
  pagination `total` counts rows the caller cannot see, and offsets skip invisibly.
- **I would assume admins bypass the predicate via `principal.is_admin`, and that
  `Capability.CAN_REVIEW` does *not* grant visibility.** A reviewer sees a task through
  `get_submission`, not through `list_tasks`. *If wrong:* reviewers cannot find work to review
  and the review queue looks empty.
- **I would assume the migration sets all 294 rows to `benchmark` unconditionally** (they are
  100% `provenance = benchmark_reference`, so there is no mixed population to discriminate).
  *If wrong* — if any contributor rows existed — the backfill would publish someone's draft.
  Guard it with `WHERE provenance = 'benchmark_reference'` regardless; it costs nothing and it
  makes the migration correct on a database that is not this one.
- **I would assume `can_edit` on `task_shares` is enforced nowhere this wave** — there is no task
  edit route today (edits happen via bundle re-ingest, which keys on `contributor_id`). The
  ticket's `test_collaborative_user_can_edit` therefore has nothing to call. *If wrong:* that
  acceptance test cannot be written as stated. See defects.

### Ticket defects

1. **"480 imported rows currently exist at `provenance = benchmark_reference`" (`007:67`) is
   wrong — there are 294.** The README's own investigation section says 294 rows for 244 names.
   The migration backfill count in the PR evidence should be 294.
2. **The leak canary as specified is scoped too narrowly.** Two read paths outside
   `routers/tasks.py` return task rows and neither applies any visibility rule:
   - `services/api/src/ge_api/routers/bundles.py:95-131` — `get_bundle` does `del principal` and
     returns a full `TaskRead` plus `ValidityGateRead` to any contributor holding a digest.
   - `services/api/src/ge_api/routers/review.py:175` — `get_submission` embeds `TaskRead`; gated
     on submission ownership/`CAN_REVIEW`, which is probably correct, but it is a task read path
     the canary as written would not enumerate.
3. **`test_collaborative_user_can_edit` may be unwritable.** There is no route that edits a task.
   `services/review.py:transition()` changes state; ingest creates versions keyed to
   `principal.user_id`. Either the test asserts against a service-level helper (and says so), or
   the acceptance criterion needs rewording.
4. **`test_every_task_read_route_applies_visibility` cannot be satisfied by inspection of the
   predicate alone** — a route can import `visible_to` and forget to apply it to the `count()`
   query. Recommend the canary be behavioural (create a private task, hit every enumerated route
   as a second contributor, assert 404/absent) rather than structural.

### File ownership

```
services/api/src/ge_api/db/tables/tasks.py            ← CONTESTED (008, 009)
services/api/src/ge_api/db/tables/__init__.py         ← CONTESTED (export list)
services/api/src/ge_api/services/visibility.py        NEW, sole owner
services/api/src/ge_api/routers/tasks.py              ← CONTESTED (010 adds an enqueue route)
services/api/src/ge_api/routers/bundles.py            sole owner (defect 2)
services/api/src/ge_api/routers/review.py             sole owner
services/api/src/ge_api/services/review.py            sole owner (promotion on accept)
services/api/src/ge_api/schemas.py                    ← CONTESTED (009)
packages/ge-core/src/ge_core/models/task.py           ← CONTESTED (008, 009)
services/api/migrations/versions/…_007_task_visibility_and_lineage.py   NEW  (revision 007a1b2c3d4e, down_revision e7a2c8b41f36)
services/api/tests/test_migrations.py                 ← CONTESTED (task_shares must join the category_b set at :83-113)
services/api/tests/test_visibility.py                 NEW, sole owner
```

---

## 008 — Fork lineage column

### Blocking questions

**None.** Everything 008 needs already exists: `digest_check()` (`db/base.py:51`) tolerates NULL
by construction, and the two behaviours it asserts are testable without a fork route. The one
real decision — same migration as 007 — the ticket already makes (`008:50`), and I agree with it.

The only thing worth confirming is operational, not technical: **008 must share a worktree with
007**, because it edits the same three files and the same migration. Splitting them across
worktrees turns a zero-question ticket into three merge conflicts.

### Assumptions I would otherwise make silently

- **I would assume `forked_from_digest` references `tasks.digest` semantically but carries no
  FK.** `digest` is unique so an FK is *possible*, but a fork of a task whose parent version was
  later deleted should not cascade or block — and the ticket says "a fork must never be
  confusable with the version of the parent it came from". *If wrong:* an FK with
  `ON DELETE RESTRICT` makes parent rows undeletable, which is a real constraint nobody asked
  for.
- **I would assume "a fork is created private" is expressed as a test plus a documented
  invariant, not a CHECK constraint.** A constraint `forked_from_digest IS NULL OR visibility =
  'private'` would be wrong the moment a fork is legitimately shared later — it constrains the
  row forever, not the insert. *If wrong:* the first contributor to share their fork hits an
  IntegrityError with no way forward.
- **I would assume the "no inherited diagnostics" test asserts absence of a
  `validity_gate_results` row, since that is the only diagnostics table that exists today.**
  Reviews and trials attach to submissions and trials respectively, and a new task row has
  neither by construction. *If wrong:* the test is weaker than §8.4g implies, but not incorrect.
- **I would assume the index is a plain btree on `forked_from_digest`, partial on
  `IS NOT NULL`.** Forks will be a small minority of rows for a long time; a full index over 294
  mostly-NULL values is wasted. *If wrong:* nothing breaks, it is just larger.

### Ticket defects

1. **The acceptance command is wrong.** `uv run pytest services/api/tests/test_migrations.py
   services/api/tests/ -q -k lineage` — `-k lineage` filters the *whole* selection, so no test in
   `test_migrations.py` will match unless it has "lineage" in its name, and passing the file
   explicitly alongside the directory is redundant. `uv run pytest services/api/tests/ -q -k
   lineage` is what is meant.
2. **`test_fork_lineage_column_exists_and_is_digest_shaped` asserting `IntegrityError` on a
   non-`sha256:` value is correct, but note `digest_check()` also accepts NULL** — the test must
   not conclude from a passing NULL insert that the constraint is absent.

### File ownership

```
services/api/src/ge_api/db/tables/tasks.py            ← CONTESTED (007, 009)
packages/ge-core/src/ge_core/models/task.py           ← CONTESTED (007, 009)
services/api/src/ge_api/schemas.py                    ← CONTESTED (007, 009)
(no migration of its own — rides 007's file)
services/api/tests/test_lineage.py  or merged into test_visibility.py
```

**Migration: none.** Folded into `007a1b2c3d4e`.

---

## 009 — Void is not zero

### Blocking questions

**Q9.1 — Is `gate_error` free text or a taxonomy?** (Explicitly asked.) The spec gives exactly
one observed failure mode: `RewardFileNotFoundError` (§5.3a). The spike also names "a broken
verifier, missing artifact, or unresolvable image" (§8.4b) — three causes, all of which surface
as the same symptom.

- **Option A — free text.** One nullable `TEXT`. Matches the repo's own precedent for
  under-determined vocabularies: `TaskEnvironmentImage.role` is free text ("Harbor may grow a
  third phase"), `McpIntake.scope` is free text ("inventing a second vocabulary for a two-valued
  field is not worth a migration"), and `Task.domain`/`difficulty` are free text for the same
  reason.
- **Option B — enum now** (`reward_file_missing | image_unresolvable | verifier_crashed |
  harness_error`). A four-member taxonomy invented from n=1 evidence.
- **Option C — free text now plus an additive nullable enum column later**, once 010 and 015
  have produced real failures to classify.

**Recommendation: A, explicitly framed as C's first step.** Say so in the column docstring:
"free text until we have observed enough failures to classify; an enum added later is additive
and cheap, a wrong enum shipped now is a migration." The one thing to add is that `gate_error`
must be **written by the gate runner only** — `_write_gate` (`services/bundles.py:444`) leaves it
NULL, and NULL must keep meaning "the harness did not fail", not "we don't know".

**Q9.2 — What does `passed` do when the exception columns are NULL?** `nop_exceptions` is NULL on
all 294 existing rows and on every row `_write_gate` writes. Two spellings:

- **`COALESCE(nop_exceptions, 0) = 0`** — a never-run gate does not fail *on this clause* (it
  still fails on `nop_reward`).
- **`nop_exceptions = 0`** — strict; NULL makes the whole conjunction false.

Both produce `passed = false` for every row that exists today, so they are indistinguishable
*now* and will diverge the first time 010 writes a reward without an exception count.

**Recommendation: `COALESCE(nop_exceptions, 0) = 0`**, matching the existing
`COALESCE(nop_reward = 0.0, false)` idiom and its docstring reasoning verbatim — and make 010
write `0` explicitly rather than leaving NULL, so the COALESCE is a safety net rather than the
mechanism. Then extend the existing comment at `db/tables/tasks.py:233-238` rather than
replacing it, as the ticket instructs.

**Q9.3 — The read model has five names for four spec outcomes, and they are not mutually
exclusive. What is the precedence?** A single gate row can be simultaneously
`nop_reward = 0.5` (nop_positive) and `oracle_reward = 0.3` (oracle_below_one). §8.4b's table
lists four rows; the ticket names five values including `not_run`.

- **Option A — ordered precedence, first match wins:**
  `not_run` (checked_at IS NULL) → `void` (any exceptions > 0 or gate_error) → `nop_positive` →
  `oracle_below_one` → `passing`.
- **Option B — return a list of outcomes.** Honest but pushes the ordering decision onto three
  callers (API, CLI, web), which is exactly what the ticket says the read model exists to
  prevent.

**Recommendation: A, with `void` ranked above the two reward outcomes.** A void trial produced no
reward file, so any reward value on the same row is stale or meaningless and must not be the
headline. Write the precedence as an ordered tuple in one place with the ordering justified in a
comment — the ordering *is* the product decision here.

**Q9.4 — Does `passing` mean "all five checks" or "the four the gate can currently answer"?**
`quality_check_passed` is `false` on all 294 rows and 010 explicitly declines to run
`harbor check` this wave. So `passing` will be unreachable through the whole wave, and
`open_submission` (`services/review.py`) refuses to submit anything whose gate has not passed —
meaning **no task can enter review until the quality check is implemented**. That is a live
blocker on the review pipeline, not a 009 problem, but 009's read model is where it becomes
visible.

**Recommendation: `passing` mirrors the database's `passed` exactly (all five)**, and the fact
that it is currently unreachable is recorded as a known gap in the PR, not papered over with a
four-check variant. A read model that disagrees with the generated column is the precise failure
the ticket exists to prevent.

### Assumptions I would otherwise make silently

- **I would assume changing `passed` requires `DROP COLUMN passed` + `ADD COLUMN passed …
  GENERATED ALWAYS AS (…) STORED`** — Postgres cannot `ALTER` a generated expression. On 294
  rows this is instant. *If wrong* (if someone expects an in-place ALTER): the migration looks
  more destructive in review than it is, and column ordering in `\d` changes. Say it in the
  migration docstring.
- **I would assume the exception columns are `INT NULL` with a `>= 0` CHECK.** Every other
  numeric column in this schema carries one (`attempts_non_negative`, `size_non_negative`,
  `estimated_usd_non_negative`). *If wrong:* nothing breaks; it is a missed convention.
- **I would assume the read model is a `StrEnum` + a pure function in
  `ge_core.models.task`, not a property on the DB model**, so the CLI (which cannot import
  `ge_api`) can use it. *If wrong:* 011 has to re-derive the vocabulary CLI-side, which is
  exactly the "callers re-derive them" failure the ticket names.
- **I would assume `ValidityGateRead` gains `nop_exceptions`, `oracle_exceptions`, `gate_error`,
  and `outcome`.** That changes the OpenAPI surface and needs `mise openapi`. *If wrong:* the
  frontend types drift silently — nothing in this repo currently regenerates them in CI.
- **I would assume `_write_gate` is left alone** — it writes NULL exceptions and NULL
  `gate_error`, which under Q9.2's COALESCE is exactly right for "not yet run". *If wrong:*
  writing `0` at ingest would make an unrun gate claim zero exceptions, which is the same class
  of lie the existing docstring refuses to tell about `nop_reward`.
- **I would assume `gate_error` is TEXT and not JSONB.** `test_category_b_tables_have_no_jsonb`
  (`test_migrations.py:143`) fails the whole suite otherwise — `validity_gate_results` is in the
  category-B set and the test allows jsonb only in `trials`, `jobs`, `datasets`.

### Ticket defects

1. **`test_exceptions_block_pass` as written is not a valid row.** It specifies `nop_reward =
   0.0, oracle_reward = 1.0, … oracle_exceptions = 1`. A trial that threw an exception produced
   **no reward file** (§5.3a), so `oracle_reward = 1.0` alongside `oracle_exceptions = 1` is a
   state the runner cannot produce. The test is still worth having as a defence-in-depth check
   on the generated expression, but it should say so, or the row should be
   `oracle_reward = NULL, oracle_exceptions = 1`. As written it reads like a documented legal
   state and it is not one.
2. **"the existing five checks" (`009:24`) is loose.** The generated column has five *conjuncts*,
   two of which (`nop_reward`, `oracle_reward`) are the two rungs the exception counts qualify.
   Adding "zero exceptions on both rungs" makes seven conjuncts, not five plus two independent
   ones.
3. **Line reference `services/api/src/ge_api/db/tables/tasks.py:189`** points at the
   `ValidityGateResult` class declaration; the `COALESCE` expression and its comment are at
   `:233-248`. Minor, but the ticket says "extend it, do not replace the reasoning", and the
   reasoning is at the second location.

### File ownership

```
packages/ge-core/src/ge_core/models/task.py           ← CONTESTED (007, 008)
services/api/src/ge_api/db/tables/tasks.py            ← CONTESTED (007, 008)
services/api/src/ge_api/schemas.py                    ← CONTESTED (007, 008)
services/api/src/ge_api/services/bundles.py           sole owner (docstring only, if at all)
services/api/migrations/versions/…_009_gate_exceptions.py   NEW  (revision 009a1b2c3d4e, down_revision e7a2c8b41f36)
services/api/tests/test_gate.py                       NEW, sole owner
```

**Merge first.** 009 touches the smallest surface of the three migration tickets and 010 blocks
on it.

---

## 010 — Server-side validity gate

### Blocking questions

**Q10.1 — `main_score` cannot be reused as the ticket instructs.** `010:60` says "Keep one
definition of 'the main score' (`ng_cli/_harbor.main_score`) rather than a second one
server-side." Verified: `cli/pyproject.toml` declares `dependencies = ["typer>=0.15"]` and
nothing depends on `ng-cli`. `services/worker` depends on `ge-core` and `ge-api`. **The worker
cannot import `ng_cli`.** So:

- **Option A — move `main_score` (and `read_reward`) into `ge-core`**, e.g.
  `ge_core.harbor.scoring`, and have the CLI import from there. Honours the instruction, but
  edits `cli/src/ng_cli/_harbor.py`, which **011 also owns**.
- **Option B — add `ng-cli` as a worker dependency.** Backwards: the CLI is the thin client, the
  worker is the server; this makes a server depend on a client's private module.
- **Option C — reimplement server-side.** Two definitions, which is precisely what the ticket
  forbids.

**Recommendation: A**, with the `ng_cli/_harbor.py` edit reduced to a re-export
(`from ge_core.harbor.scoring import main_score, read_reward`) so the collision with 011 is one
import line rather than a moved function body. This needs coordinating with whoever owns 011
before dispersal.

**Q10.2 — One worker kind or two?** `WorkerSettings.kind` defaults to `"harbor_run"` and
`claim_and_launch` claims `kinds=[self._settings.kind]`
(`services/worker/src/ge_worker/service.py:120`) — **one kind per worker process**. A
`validity_gate` kind therefore needs one of:

- **Option A — `kinds: list[str]`** on the settings, so one process claims both. Small change,
  one process in dev, and the ticket's "do not add a second queue" is satisfied literally.
- **Option B — second worker process** with `GE_WORKER_KIND=validity_gate`. No code change to
  the claim path, but P0 dev/CI now needs two processes and 014's end-to-end story gets a second
  moving part.
- **Option C — reuse `harbor_run` kind and branch on the payload.** Cheapest, and it defeats the
  purpose of `kind` being a routing key (`db/tables/jobs.py:70`).

**Recommendation: A.** `WorkerSettings.kind: str` → `kinds: list[str] = ["harbor_run"]`, claim
passes it through. It is roughly ten lines and it is the change the `kind` column was designed
for.

**Q10.3 — A gate run is two Harbor runs, but `JobSubmission` models one.** `JobSpec` carries a
single `harbor_job_config`, `RunHandle` a single `external_ref`/`output_dir`, and
`ingest_job_result` writes to `trials`/`trial_rewards`. A gate needs nop **and** oracle, and its
result belongs in `validity_gate_results`.

- **Option A — one `harbor_job_config` expressing both agents.** Harbor's `JobConfig` fans out
  across agents natively (that is the seam the runner port exists to preserve, per
  `ports/runner.py:1-12`). One job, one handle, one `collect()`, and the gate writer reads two
  agent results out of the JobResult. **Honours D11 best.**
- **Option B — two `JobSubmission` rows plus a parent.** Adds a job-dependency concept the queue
  does not have.
- **Option C — one job, the gate handler shells out to Harbor twice itself.** Bypasses
  `JobRunner`, loses resumability, and breaks the restart guarantee documented at
  `service.py:16-21`.

**Recommendation: A**, and confirm early that Harbor 0.21.0's `JobConfig` accepts two agents
against one task path — if it does not, this becomes B and the estimate moves from M to L.

**Q10.4 — Do the gate's trials also land in `trials`/`trial_rewards`?** A gate run is two real
metered trials. Recording them makes cost attribution and 013's backfill correct; not recording
them makes `trials` mean "trials a lab paid for".

**Recommendation: yes, record them** (the existing `ingest_job_result` path already does it) and
have the gate writer read `validity_gate_results` values from those rows. One ingest path, and
the metered work is visible in `cost_attribution` where §5.5 wants it.

### Assumptions I would otherwise make silently

- **I would assume "idempotent per digest" is already free and 010 adds no migration.**
  `validity_gate_results.task_id` is the primary key and a changed digest means a new `tasks`
  row means a new `task_id`. The ticket's two idempotency requirements are structural
  consequences of the existing schema, not work. *If wrong:* someone writes a redundant unique
  constraint on `(task_id, digest)` and a migration that did not need to exist joins the chain.
- **I would assume the gate writer asserts `gate.digest == task.digest` before writing** and
  refuses otherwise, rather than trusting the join. Cheap, and it is the check that catches a
  re-gate racing an edit.
- **I would assume `submit()` gains a `kind` parameter.** `JobService.submit`
  (`service.py:72-104`) calls `store.enqueue(...)` **without** `kind`, so every job today is
  `harbor_run` regardless of what the store supports. *If wrong:* gate jobs enqueue as
  `harbor_run` and get claimed by the wrong handler.
- **I would assume `estimated_usd` for a gate run is passed by the caller, not guessed.** nop and
  oracle are cheap but not free, and `check_ceiling` with `estimated_usd = 0.0` is a metering
  no-op — which would make the ticket's "pre-flight cost check" ceremonial. *If wrong:* the
  acceptance criterion is satisfied by a call that can never refuse.
- **I would assume the enqueue endpoint is `POST /tasks/{task_id}/gate`, admin-or-owner only.**
  It spends money on someone else's behalf. *If wrong:* any contributor can enqueue metered runs
  against any task they can see — which after 007 lands is the entire benchmark corpus.
- **I would assume `quality_check_passed` stays `false` and therefore `passed` stays `false`**
  even on a perfect gate run. The ticket half-acknowledges this ("state explicitly in the PR
  which of the five checks were live") but its acceptance block shows `passed = t`. See defects.
- **I would assume "materialise the bundle" means fetch `archive_digest` from the storage port
  and extract to a temp dir**, reusing `extract_upload` (`services/bundles.py:468`). *If wrong:*
  a second extraction implementation appears with different tar-safety filters — and
  `extract_upload` uses `filter="data"` deliberately because it is an untrusted-input path.

### Ticket defects

1. **The acceptance block is internally contradictory.** It requires `psql` to show
   `0 | 1 | 0 | 0 | <timestamp> | t` — but `passed` is a generated column that includes
   `quality_check_passed`, which the same ticket puts out of scope ("Not in: the LLM quality
   check … keep `quality_check_passed` as-is this wave"). `_write_gate` writes it `false`.
   **`passed` cannot be `t`.** The expected output should be `f`, with the four live checks
   asserted individually — which is what the ticket's own next sentence asks for.
2. **`010:60`'s reuse instruction is not implementable** without a package move (Q10.1). As
   written it points the implementer at an import that cannot resolve.
3. **`services/worker/tests/` has no `-k gate`-shaped surface today**; the suite is
   `test_durability.py` and `test_ingest.py`, with `harbor_fixtures.py` providing fakes. A gate
   test needs a fake runner that emits a two-agent JobResult — that fixture does not exist and
   is unbudgeted in an M estimate.
4. **`docs/spike/a1` as the acceptance task is unverified by this harvest.** The ticket offers it
   or "a `harbor`-scaffolded hello-world" as alternatives; whichever is chosen needs to be named
   before dispersal so the PR evidence is reproducible.

### File ownership

```
services/worker/src/ge_worker/service.py              sole owner
services/worker/src/ge_worker/settings.py             sole owner  (kind -> kinds)
services/worker/src/ge_worker/store.py                sole owner  (claim already takes kinds)
services/worker/src/ge_worker/gate.py                 NEW, sole owner
services/api/src/ge_api/routers/tasks.py              ← CONTESTED (007)
services/api/src/ge_api/schemas.py                    ← CONTESTED (007, 009)
packages/ge-core/src/ge_core/harbor/scoring.py        NEW  (Q10.1 option A)
cli/src/ng_cli/_harbor.py                             ← CONTESTED (011)
services/worker/tests/test_gate.py                    NEW, sole owner
services/worker/tests/harbor_fixtures.py              sole owner (new two-agent fixture)
```

**Migration: none.** Depends on 009's columns being in the database, so it must merge after 009.

---

## 017 — Image origin

### Blocking questions

**Q17.1 — What does the corpus FK point at, and can it be set where the ticket implies?** The
ticket wants "nullable FK from an imported image to the corpus that brought it". The only
candidate is `datasets` — but two things make this less simple than it reads:

- `datasets` is unique on `(name, content_hash)`. Ticket 003 regenerates the manifest, which
  changes the content hash, which creates a **second** dataset row for the same corpus. An image
  FK to `dataset_id` therefore points at one *manifest version*, not at "the apex corpus".
- **Ordering:** in `services/api/src/ge_api/services/ingest.py`, `ImageCache` is constructed and
  images are interned at **:477**, while `_upsert_dataset` runs at **:538**, after every task.
  At intern time the dataset row does not exist yet.

Options:

- **A — FK to `datasets.dataset_id`, filled by a post-pass** after `_upsert_dataset` returns
  (`UPDATE environment_images SET dataset_id = … WHERE image_id IN (interned ids)`). Real FK,
  five extra lines, and the FK legitimately points at the manifest version that introduced the
  image.
- **B — FK to `datasets.dataset_id`, with `_upsert_dataset` moved before the task loop.** Cleaner
  data flow but changes ingest ordering, and the dataset row's `task_count`/`content_hash` are
  computed from `entries` which *are* available up front — so this is feasible, just a larger
  blast radius on a file 003/005/006 also touch.
- **C — a plain `corpus_name TEXT` column.** No FK, survives manifest regeneration, and gives up
  referential integrity in the half of the schema §7.1 says must have it.

**Recommendation: A.** It respects §7.1's category-B "real foreign keys" rule, keeps the ingest
ordering that 003/005/006 are simultaneously editing untouched, and the version-specific
semantics are arguably correct — "which manifest brought this image in" is a more precise answer
than "which corpus". Document that semantics on the column, because the obvious reading is the
looser one.

**Q17.2 — Is `image_origin` decided by the caller or inferred?** There is exactly **one** insert
path (`ingest.py:801`, inside `ImageCache.intern`) and it currently serves only corpus ingest.

- **A — `ImageCache.__init__(origin: ImageOrigin)`**, passed by the caller. Corpus ingest passes
  `imported`; 018's composed-image builder passes `composed`; a future platform-image registrar
  passes `platform`. Matches the ticket's "every insert path must state which it is".
- **B — infer from `registry_host is None`** or similar. Exactly the "defaulted value that is a
  wrong answer looking like an answer" the ticket warns against.

**Recommendation: A**, and make it a required keyword argument with no default so a new call site
cannot compile without deciding.

### Assumptions I would otherwise make silently

- **I would assume `NOT NULL with no default` is achieved as add-nullable → backfill → set
  NOT NULL**, all inside one migration. A direct `ADD COLUMN … NOT NULL` with no default fails
  on a table with rows. *If wrong:* the migration errors on any database that has the 2 rows,
  which is every real one.
- **I would assume the enum is `ImageOrigin` in `ge_core.models.catalog`**, next to
  `ImageDigestSource`. Note `EnvironmentImage` itself has **no** pydantic counterpart in
  `ge_core` — only the enum lives there — so no model class needs a new field. *If wrong:* the
  enum lands in `ge_api` and breaks the `db/base.py:77` rule.
- **I would assume the new enum's `downgrade()` drops the type** (`_IMAGE_ORIGIN.drop(...,
  checkfirst=True)`). *If wrong:* `test_migration_round_trips` fails for the whole repo, not just
  this ticket.
- **I would assume `EnvironmentImageRead`/OpenAPI is unaffected** — there is no environment-image
  API route today (`routers/` has no catalog-image endpoint). *If wrong:* `mise openapi` is a
  no-op for this ticket, which is what I would report in the PR.
- **I would assume the backfill is `UPDATE environment_images SET image_origin = 'imported'`
  unconditionally** — both existing rows are apex's. *If wrong on a different database:* scope it
  to `repository LIKE 'apex-agents%'` and leave anything else for a human. Cheap insurance.
- **I would assume `services/api/tests/test_environment_images.py` currently has no database
  tests at all** — verified, it is pure `parse_reference`/`resolve_image` unit tests with a
  `requires_docker` skip marker and no `session` fixture. Adding the corpus-traceability test
  means introducing DB fixtures to that file. *If wrong:* nothing, but the ticket's S estimate
  assumes a file that already has the harness and it does not.

### Ticket defects

1. **`depends_on: [012]` is questionable.** 012 certifies capability against the five-verb
   contract and proposes *its own* fields on `environment_images`. 017 adds an orthogonal
   provenance column. Neither reads the other's columns. The real dependency is **migration
   ordering only** — and under the convention above that is handled by the integrator, not by
   blocking 017 behind 012. Since 017 is a day-one-capable S ticket sitting behind an M, this
   dependency costs schedule for no technical reason. **Recommend: drop it, and note that 012
   and 017 both alter `environment_images` so their migrations must be sequenced.**
2. **The acceptance `select image_origin, count(*) … returns imported | 2` is satisfiable** —
   confirmed, exactly 2 rows exist. Good. But note `apex-agents-grader:0.2.0` was interned via
   `extra_images` and is linked to **no** task (`task_environment_images` has 50 rows, all
   `role = agent`), so "what does the apex suite need" is *still* not answerable by join after
   this ticket — the grader is reachable only via the corpus FK 017 adds. Worth stating as the
   reason the corpus FK matters more than it looks.
3. **"Amend §5.3e in SPEC.md" points outside this repo.** SPEC.md lives at
   `/Users/djb/Projects/studio/.notes/NEXT-GEN/SPEC.md`, not in `general-environments`. A
   worktree of `general-environments` cannot edit it. Either the spec amendment is a separate
   task in the other repo, or it needs to be recorded in the ticket and handed off.

### File ownership

```
packages/ge-core/src/ge_core/models/catalog.py        sole owner (ImageOrigin enum)
services/api/src/ge_api/db/tables/catalog.py          ← CONTESTED (012 also alters environment_images)
services/api/src/ge_api/services/ingest.py            ← CONTESTED (003, 005, 006 all edit this file)
services/api/migrations/versions/…_017_image_origin.py  NEW  (revision 017a1b2c3d4e, down_revision e7a2c8b41f36)
services/api/tests/test_environment_images.py         sole owner
```

`services/api/src/ge_api/services/ingest.py` is the hottest file in the whole wave — 003, 005,
006, and 017 all edit it. 017's edit is small and localized to `ImageCache` (lines ~755-825);
worth landing **early** so the larger ingest tickets rebase onto it rather than the reverse.

---

## Cross-cluster summary

**Contested files, ranked by number of tickets touching them:**

| file | tickets |
|---|---|
| `services/api/src/ge_api/services/ingest.py` | 003, 005, 006, 017 |
| `packages/ge-core/src/ge_core/models/task.py` | 007, 008, 009 |
| `services/api/src/ge_api/db/tables/tasks.py` | 007, 008, 009 |
| `services/api/src/ge_api/schemas.py` | 007, 008, 009, 010 |
| `services/api/src/ge_api/routers/tasks.py` | 007, 010 |
| `services/api/tests/test_migrations.py` | 007 (new table in the expected set), 019 (single-head check) |
| `services/api/src/ge_api/db/tables/catalog.py` | 012, 017 |
| `cli/src/ng_cli/_harbor.py` | 010, 011 |

**Recommended grouping:** 007 and 008 share one worktree (same migration, same three files, and
008 has zero open questions). 009 lands first and alone. 017 lands early to get ahead of the
ingest tickets. 010 lands last in the cluster and after 009.

**Two facts nobody has named that affect the whole wave:**

1. **No task can currently enter review.** `open_submission` (`services/api/src/ge_api/services/
   review.py`) refuses any task whose gate has not passed; `passed` is `false` on all 294 rows
   and stays false while `quality_check_passed` is out of scope (010) — so the review pipeline
   is unreachable for the duration of this wave. Not a defect in any one ticket, but it means
   007's "promotion to benchmark is a review outcome" has no path anyone can walk yet, and the
   migration backfill is the *only* way the corpus becomes visible.
2. **`alembic check` is a hard gate on every worktree.** Any model edit without a matching
   migration fails `test_schema_matches_models`, which runs in every API suite — so "I'll add the
   migration in the next PR" is not available to anyone in this wave.
