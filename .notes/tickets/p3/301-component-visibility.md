---
id: 301
title: Component visibility — private or community, one model for everything a contributor makes
spec: "D17, D20, §8.4h step 4, §8.4"
depends_on: [007]
estimate: S
---

## Context
§8.4h step 4 is explicit: after a contributed MCP server passes review, **the author** chooses
whether it goes to the community catalog or stays private — "usable across that author's own
tasks, invisible to others" — and the spec names the reason to build it that way: "same
visibility model as tasks (D17), applied to components — one mental model for everything a
contributor makes."

Tasks got that model in 007 (`tasks.visibility` plus `task_shares`). Components did not.
`RegistryComponent` (`services/api/src/ge_api/db/tables/catalog.py:191`) and `CatalogApp`
(`:44`) carry only `review_state`, which answers "has this been checked" — a different
question from "who can see it". The consequence today is that an approved component is
implicitly global and a private-but-approved component is unrepresentable, so the author's
choice in §8.4h step 4 has nowhere to land.

This is small and it is first, because 302's selector, 304's promotion gate, and 310's
publishing flow all need to filter on it and none of them should invent their own answer.

## Scope
In:
- `visibility` column on `registry_components` and `catalog_apps`: `pg_enum`, values
  `private | community`, `NOT NULL`, server default `private`. Two values, not six — see the
  spec gap below.
- **Orthogonal to `review_state`, and tested as such.** A private component still needs
  review to leave the author's own tasks (§8.4h step 3); an approved component does *not*
  become community by being approved. Both directions have a test.
- A DB-level constraint that `visibility = 'community'` requires `review_state = 'approved'`.
  Follow 007's precedent (`LISTING_PROVENANCE_TRIGGER`, `db/tables/tasks.py:~175`) and prefer
  a constraint or trigger over a route check — a second write path must not be able to skip it.
- One reusable component-visibility predicate mirroring 007's `visible_to(principal)`,
  returning a SQLAlchemy expression, applied in `list_apps`
  (`services/api/src/ge_api/routers/catalog.py:48`) and `list_components` (`:229`). Visible
  set = community ∪ own private ∪ everything, if admin.
- Publisher-set route: the author flips their own approved component to `community`. A
  reviewer cannot do it for them — §8.4h step 4 says the decision is the author's.

Not in:
- Paid/free mechanics and revenue attribution (313).
- The review workflow that produces `approved` (304).
- Sharing a private component with a *named* other user. Tasks have `task_shares`;
  components do not need it yet and the spec does not ask for it.

## Acceptance
```
uv run pytest services/api/tests/test_catalog_visibility.py -q
```
passes, including:
- `test_component_defaults_to_private`
- `test_approved_component_is_not_automatically_community`
- `test_community_requires_approved` — the DB rejects the update, not the route
- `test_other_contributor_does_not_see_private_component` — absent from `list_components`,
  404 (not 403) on direct GET, matching 007's existence-does-not-leak rule
- `test_reviewer_cannot_publish_on_authors_behalf`

```
psql -U ge -d ge -c "select visibility, review_state, count(*) from registry_components group by 1,2"
```
shows every existing row at `private` after migration — no row is silently promoted by the
backfill.

## Spec gap
D17 gives tasks a six-state ladder (`private → shared → collaborative → rfq_submitted →
benchmark | listed`). §8.4h gives components exactly two states and no sharing verb. That is
a deliberate narrowing, not an oversight to fix here: a component has no RFQ and no benchmark
promotion. Record it in SPEC §8.4 so the next reader does not "restore" the missing rungs.

## Notes
- Enum helper: `pg_enum` in `services/api/src/ge_api/db/base.py`. Migration head is
  `e7a2c8b41f36` (`services/api/migrations/versions/20260817_2130_environment_images.py:47`).
- `SecurityReviewState` (`packages/ge-core/src/ge_core/models/catalog.py`) already documents
  why `task_scoped` is a terminal legal state rather than a backlog item. Visibility is the
  axis that makes that documentation actionable.
- `Principal` shape and `is_admin`: `packages/ge-core/src/ge_core/ports/identity.py`.
