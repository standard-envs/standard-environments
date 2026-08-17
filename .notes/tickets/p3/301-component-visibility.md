---
id: 301
title: Component visibility — the column where P1 ends and P3 begins
spec: "D17, D20, §8.4h step 4, §8.4, §5.4"
depends_on: [007, 101]
estimate: S
---

## Context
§8.4h step 4 is explicit: after a contributed MCP server passes review, **the author** chooses
whether it goes to the community catalog or stays private — "usable across that author's own
tasks, invisible to others" — and the spec names the reason to build it that way: "same
visibility model as tasks (D17), applied to components — one mental model for everything a
contributor makes."

This wave's boundary with P1 runs exactly through that sentence. P1 delivers private use: the
app selector, the catalog surface, and adding your own MCP server by GitHub address for your
own tasks — which §5.4 stage 1 permits with no review at all, "because the blast radius is one
task the contributor already controls." P3 owns everything that makes a component visible to
somebody else. So the boundary is not a process or a hand-off document; it is a column, and
this is that column.

Tasks got the model in 007 (`tasks.visibility` plus `task_shares`). Components did not.
`RegistryComponent` (`services/api/src/ge_api/db/tables/catalog.py:191`) and `CatalogApp`
(`:44`) carry only `review_state`, which answers "has this been checked" — a different
question from "who can see it". The consequence today is that an approved component is
implicitly global and a private-but-approved component is unrepresentable, so the author's
choice in §8.4h step 4 has nowhere to land.

Small, and first, because 304, 305, and 307 all filter on it and none of them should invent
their own answer.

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
- **P1's selector consumes this predicate**, rather than P1 and P3 each computing a visible
  set. The selector is P1's surface; what it may show is this ticket's answer. If P1 shipped
  its own filter first, replacing it is part of this ticket, not a follow-up.
- Publisher-set route: the author flips their own approved component to `community`. A
  reviewer cannot do it for them — §8.4h step 4 says the decision is the author's.

Not in:
- The selector, the catalog browse surface, and private MCP intake by GitHub URL — all P1.
- Paid/free mechanics and revenue attribution (310).
- The review workflow that produces `approved` (303, 304, 305).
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
- `test_selector_shows_own_private_and_community_only` — driven through P1's selector endpoint,
  so the two waves are proven to share one predicate

```
psql -U ge -d ge -c "select visibility, review_state, count(*) from registry_components group by 1,2"
```
shows every existing row at `private` after migration — no row is silently promoted by the
backfill. Everything P1 created for private use stays private until its author acts.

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
  axis that makes that documentation actionable: task-scoped and private is a finished state,
  not a queue.
- `Principal` shape and `is_admin`: `packages/ge-core/src/ge_core/ports/identity.py`.
