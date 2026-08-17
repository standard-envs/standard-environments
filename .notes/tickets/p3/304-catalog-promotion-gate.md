---
id: 304
title: Catalog promotion gate — review decision, signed rebuild, author's publish choice
spec: "§5.4 stage 2, §8.4h steps 3-4, D20"
depends_on: [301, 303]
estimate: M
---

## Context
§5.4 splits contributed MCP servers into two stages. Stage 1 is task-scoped and needs no
review: "the blast radius is one task the contributor already controls, and the image is
reproducible from the pin." Stage 2 is catalog promotion, and it is a gate: scanned, reviewed,
and — the sentence that decides this ticket's shape — "approved entries are rebuilt by us from
the pinned commit into a signed image; we never promote a contributor-supplied binary."

The database already enforces the important half. `approved_intake_has_signed_image`
(`services/api/src/ge_api/db/tables/catalog.py:280`) makes approval impossible without an
image reference we set. What does not exist is any route or workflow that moves an intake
through the states: `routers/catalog.py` has `review_app` for an already-created app (`:183`)
and nothing at all for intake.

## Scope
In:
- **Intake lifecycle routes.** Submit `(repo_url, commit, scope, task_id?)`; attach a 303 scan;
  reviewer transitions `submitted → in_review → approved | rejected`. Reviewing is a
  capability (`can_review`, §6.2), not a role.
- **Signed rebuild from the pinned commit.** We clone, we build, we tag, we record
  `signed_image_ref`. A contributor-supplied image reference is never accepted as the promoted
  artifact — assert this in a test, because it is the one rule in §5.4 whose violation would
  be invisible afterwards.
- **Promotion writes the catalog row.** On approval, mint the `catalog_apps` row and set
  `promoted_app_id`, populating tools and credentials from the scan's findings (303) rather
  than from the submitter's claims, plus the matching `registry_components` row of
  `kind = 'catalog_app'` — the `catalog_app_has_app` constraint (`catalog.py:212`) already
  requires the two to agree.
- **The publish choice is the author's** (§8.4h step 4): after approval the author sets 301's
  `visibility` to `community` or leaves it `private`. The reviewer approves; the reviewer does
  not publish.
- **New upstream release re-enters review.** Same repo, new commit is a new intake row, which
  the existing unique constraint on `(repo_url, source_commit, scope)` already models. The
  route must not "update" an approved intake to a new commit.
- **Revocation.** `SecurityReviewState.REVOKED` exists and nothing uses it. Implement it: a
  revoked app disappears from the selector (302) and from `list_apps`, while tasks already
  built against it keep resolving, because they pin a resolved image digest (017) rather than
  the catalog row. Those tasks are flagged, not broken — see the spec gap.

Not in:
- The scanning itself (303).
- The dev-container path that produces most intakes (307). This ticket accepts an intake from
  any source, including a plain URL submission.
- Paid components and revenue share (313).

## Acceptance
```
uv run pytest services/api/tests/test_mcp_promotion.py -q
```
passes end to end: submit intake → attach scan → approve → a `catalog_apps` row exists with
tools and credentials drawn from the scan → the author publishes → the app appears in another
user's selector.

Plus, individually:
- `test_approval_without_signed_image_is_rejected` — the DB constraint fires, and the route
  does not paper over it.
- `test_supplied_image_ref_is_never_promoted` — an intake carrying an attacker-chosen image
  reference is approved only against the image *we* built.
- `test_new_commit_is_a_new_intake` — updating an approved intake's commit is refused.
- `test_revoked_app_absent_from_selector_but_pinned_task_still_resolves`.
- `test_reviewer_cannot_set_visibility` (pairs with 301).

```
psql -U ge -d ge -c "select scope, review_state, count(*) from mcp_intake group by 1,2"
```
shows `task_scoped` rows sitting at `task_scoped` state indefinitely without being treated as
a backlog — assert no job sweeps them into `submitted`.

## Spec gap
**Revocation is unspecified.** §5.4 describes promotion and re-review but says nothing about
what happens when an already-promoted component is later found vulnerable — specifically to
tasks built on it, to listings selling those tasks, and to benchmark suites containing them.
Proposal, to be written back into §5.4: revocation removes the component from selection
immediately, flags every task whose build spec references it, and flags rather than withdraws
any listing — a buyer already holding a package cannot be un-sold, and pretending otherwise
would be worse than telling them. Diagnostics stay valid because they describe measured bytes
(§8.4f).

## Notes
- Existing review-state vocabulary lives in `SecurityReviewState`
  (`packages/ge-core/src/ge_core/models/catalog.py`); do not add a parallel one.
- `McpIntake.scope` is deliberately plain text rather than an enum (`catalog.py:298`) — the
  docstring explains why. Leave it.
- The review pipeline for *tasks* (P2) is a different state machine on a different table.
  Share the reviewer-assignment mechanics if they fit; do not merge the enums.
