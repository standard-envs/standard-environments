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
