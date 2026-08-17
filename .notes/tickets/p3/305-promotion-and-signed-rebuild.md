---
id: 305
title: Promotion — signed rebuild from the pinned commit, catalog row, author's publish choice
spec: "§5.4 stage 2, §8.4h step 4, D20, §8.4"
depends_on: [301, 304]
estimate: M
---

## Context
§5.4 states the rule that shapes this ticket: "Approved entries are rebuilt by us from the
pinned commit into a signed image — **we never promote a contributor-supplied binary.**"

The database already enforces the important half. `approved_intake_has_signed_image`
(`services/api/src/ge_api/db/tables/catalog.py:280`) makes approval impossible without an image
reference we set, and the constraint's comment says exactly why. What does not exist is the
build that produces that reference, the catalog row it becomes, or the author's publish choice
that follows.

§8.4h step 4 is emphatic about the last part: the publish decision is "**the author's, not
ours**". A reviewer clears a component for sharing; the author decides whether to share it.
Conflating those two — approving *and* publishing in one action, which is the natural thing to
build — takes a decision away from the person the spec assigns it to.

## Scope
In:
- **Signed rebuild from the pinned commit.** We clone at `source_commit`, we build, we tag, we
  record `signed_image_ref`. The build runs in 302's sandbox — building a repo executes its
  build scripts, which is running its code.
- **Never promote what was handed to us.** An intake carrying an image reference chosen by the
  submitter is approved only against the image *we* built. Test it, because a violation here
  would be invisible afterwards: the row would look identical.
- **Promotion writes the catalog row.** On approval, mint the `catalog_apps` row and set
  `promoted_app_id`, populating tools (`catalog_app_tools`) and credential requirements
  (`catalog_app_credentials`) from the scan's observations and the reviewer's confirmations
  (303, 304) — never from the submitter's claims. Mint the matching `registry_components` row
  of `kind = 'catalog_app'`; the `catalog_app_has_app` constraint (`catalog.py:212`) already
  requires the two to agree.
- **The author's publish choice** (§8.4h step 4): after approval, the author sets 301's
  `visibility` to `community` or leaves it `private`. An approved-but-unpublished component is
  a normal, stable state, and the UI must not present it as an unfinished one.
- **Attribution on publish.** A community component is "creditable to its author" (§8.4h step
  4) — the publisher is displayed with the component, and the publisher id is what 310's
  economics later join on.
- **Credential declarations travel.** §5.4: catalog apps declare required credentials in their
  manifest, and the platform prompts at run time and injects per run, "never persisting a
  contributor's key into an image." The promoted row carries the declarations; the signed image
  carries none of the values. Assert the second half.
- **A new upstream release re-enters review.** The route must refuse to re-point an approved
  intake at a new commit; the existing unique constraint on `(repo_url, source_commit, scope)`
  already models a new commit as a new intake.

Not in:
- The scan (303) and the decision (304).
- Revocation and re-review scheduling (306).
- The selector that consumes the promoted app — P1 owns it, and 301 gives it the predicate.
- Paid components (310).

## Acceptance
```
uv run pytest services/api/tests/test_promotion.py -q
```
passes end to end: approved intake → signed rebuild → `catalog_apps` row exists with tools and
credentials drawn from scan and reviewer, not from the submission → author publishes → the app
appears to another user through P1's selector.

Individually:
- `test_approval_without_signed_image_is_rejected` — the DB constraint fires and the route does
  not paper over it.
- `test_supplied_image_ref_is_never_promoted`.
- `test_promoted_manifest_comes_from_scan_not_submission` — a submission claiming three tools
  where the scan observed five promotes with five.
- `test_approved_component_stays_private_until_author_publishes`.
- `test_signed_image_contains_no_credential_values`.
- `test_new_commit_is_a_new_intake`.

```
psql -U ge -d ge -c "select signed_image_ref is not null, visibility, count(*) from mcp_intake i join catalog_apps a on a.app_id = i.promoted_app_id group by 1,2"
```
shows every promoted app with a signed image, and none at `community` without an author action.

## Spec gap
**§5.4 says "signed image" and nothing signs anything.** Signature here could mean a container
image signature with a verifiable key (cosign-style), or it could mean "an image reference we
control in a registry we own". Those give very different guarantees to a buyer who receives a
package (§8.1a) and pulls its images: one is verifiable by them, the other requires trusting
our registry. Since §5.3e already requires resolving images to digests rather than tags for
exactly this reason, real signing is the coherent choice — but it is unstated, and P0 ticket
018 currently leaves `registry_host` NULL with "not yet portable" as the honest answer. Propose
deciding it in §5.4 alongside the registry story, not inside this ticket.

## Notes
- `McpIntake`'s docstring (`catalog.py:256-270`) explains why `task_scoped` is terminal and
  legal. Promotion is opt-in from that state, never a graduation from it.
- Image identity and provenance already exist: `EnvironmentImage` (`catalog.py:333`) with
  017's `image_origin`. A promoted component's image is `platform` origin — we built it — and
  recording it otherwise loses the "which images are ours to patch when a CVE lands" query 017
  exists to answer.
- `services/api/src/ge_api/routers/catalog.py:183` has a `review_app` route for an
  already-created app. Decide whether it survives or is replaced by the intake path; two ways
  to approve an app is one too many.
