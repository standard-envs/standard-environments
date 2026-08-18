---
id: 008
title: Fork lineage column — parent digest on tasks
spec: "D20, §8.4g, §8.4a"
depends_on: [007]
estimate: S
---

## Context
Forking and the parent-vs-fork diagnostic diff are P1+, but the spec is explicit that the
lineage column belongs in the schema now: "cheap now, migration later otherwise". Lineage is
a **parent digest**, not a parent row id, because diagnostics join by digest and a fork must
never be confusable with the version of the parent it came from.

## Scope
In:
- `tasks.forked_from_digest TEXT NULL` with the same `digest_check` constraint the other
  digest columns carry, plus an index (lineage is queried "show me forks of X").
- Enforce at write time that a fork is created `private` regardless of the parent's
  visibility (D17) — a check constraint or the fork service path, whichever is available;
  if no fork route exists yet, encode it as a documented invariant plus a test on the
  model/service helper.
- Explicitly do **not** copy any diagnostics, gate results, or reviews to the child row. A
  fork is a new digest and starts with none (§8.4g); make that a test, because it is named
  in the spec as the single most misleading thing this feature could do.

Not in:
- The fork route, the fork UI, or the parent-vs-fork diff. P1+.
- A `forks` table. One nullable column expresses the whole relationship.

## Acceptance
```
uv run pytest services/api/tests/test_migrations.py services/api/tests/ -q -k lineage
```
passes, including:
- `test_fork_lineage_column_exists_and_is_digest_shaped` — inserting a non-`sha256:`-prefixed
  value raises `IntegrityError`.
- `test_fork_starts_private_and_without_diagnostics` — a row created with
  `forked_from_digest` set has `visibility = private` and no `validity_gate_results` row.

```
psql -U ge -d ge -c "\d tasks" | grep forked_from_digest
```
shows the column, nullable, with its index.

## Notes
- `digest_check` helper: `services/api/src/ge_api/db/base.py`, already used for
  `tasks.digest` and `tasks.archive_digest` (`db/tables/tasks.py:53-58`).
- Keep it in the same migration as 007 if they land together; a single schema migration for
  both visibility and lineage is fine and cheaper to review.

## Review

Implemented inside 007's migration (`007a1b2c3d4e`) as this ticket's own note
directs. Tests live in `services/api/tests/test_task_visibility.py` under
`class TestForkLineage` — 4 tests, all passing.

### Ticket defects, both confirmed

1. **The acceptance command is wrong as written.** `-k lineage` filters the
   whole selection, so naming `test_migrations.py` alongside the directory adds
   nothing. Both forms were run and both pass; the corrected form is
   `uv run pytest services/api/tests/ -q -k lineage`.

   The tests are wrapped in a `TestForkLineage` class purely so `-k lineage`
   selects both while each keeps the exact name this ticket specifies —
   pytest's `-k` matches the whole node id, and neither
   `test_fork_starts_private_and_without_diagnostics` nor the module name
   contains "lineage".

2. **`digest_check()` tolerates NULL by construction**, so a passing NULL
   insert proves nothing about whether the constraint exists. The test asserts
   the NULL case and the malformed case separately, in that order.

### Decisions

- **No FK on `forked_from_digest`.** `tasks.digest` is unique so one is
  possible, and it would either cascade a fork away with its parent or make the
  parent undeletable. `test_fork_lineage_does_not_constrain_the_parent` asserts
  a fork may name a digest that is not in the table.
- **"A fork starts private" is an INSERT-time trigger clause, not a CHECK.** A
  CHECK would constrain the row forever and the first contributor to
  legitimately share their fork would hit an IntegrityError with no way
  forward. The test asserts both halves: private at birth, shareable after.
- **The fork clause runs after the benchmark clause and therefore wins**, which
  is the precedence that matters: forking a public benchmark task must not
  publish the fork. Tested directly — the fork is inserted *asking* for
  `benchmark` and is refused it.
- **"No inherited diagnostics" is asserted as the absence of a
  `validity_gate_results` row**, the only diagnostics table that exists today.
  Reviews and trials attach to submissions and trials, which a new task row has
  neither of by construction. Weaker than §8.4g implies, but not incorrect.
- **Partial index** (`WHERE forked_from_digest IS NOT NULL`): forks are a small
  minority for a long time.

### Verified

```
$ psql -U ge -d ge -c "\d tasks" | grep forked_from_digest
 forked_from_digest    | text                     |           |          |
    "ix_tasks_forked_from_digest" btree (forked_from_digest) WHERE forked_from_digest IS NOT NULL
    "ck_tasks_forked_from_digest_format" CHECK (forked_from_digest IS NULL OR forked_from_digest ~ '^sha256:[a-f0-9]{64}$'::text)
```

### Not in scope, unchanged

The fork route, the fork UI, and the parent-vs-fork diff remain P1+. There is
no code path that creates a fork — the column and its invariants are ready for
one.

### The R1 rescope does not change the fork rule

The principal's clarification made benchmark tasks public and scoped
private-by-default to user-authored content once accounts exist. **A fork still
starts `private` regardless**, and that is not an inconsistency.

The two rules answer different questions. "What does a new task default to" is
the switch (`default_visibility_for_new_tasks`, public today). "What must a
fork be at birth" is a property of the row, enforced by
`TASK_VISIBILITY_TRIGGER` at INSERT and independent of the switch — because the
hazard it guards is specific: forking a *public benchmark* task must not
publish your derivative work under the parent's visibility. That hazard exists
precisely *because* benchmarks are public and clonable (R25, SPEC 8.4a), so the
rescope makes the fork rule more load-bearing, not less.

`test_fork_starts_private_and_without_diagnostics` covers exactly this: the
parent is `benchmark_reference` (public), the fork is inserted *asking* for
`benchmark`, and it lands `private`.
