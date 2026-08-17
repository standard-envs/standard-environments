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
