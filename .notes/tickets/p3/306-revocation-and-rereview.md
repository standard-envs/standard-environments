---
id: 306
title: Revocation and re-review — what happens after a shared component goes bad
spec: "§5.4, §8.4, §8.1a, §5.3e"
depends_on: [305]
estimate: M
---

## Context
`SecurityReviewState.REVOKED` exists in the enum and nothing uses it
(`packages/ge-core/src/ge_core/models/catalog.py`). That is the whole of our answer to the
question a community catalog guarantees will arrive: a component was reviewed, approved, and
shared, and then something about it turned out to be wrong.

The spec does not help. §5.4 covers promotion and says a new upstream release re-enters review;
it says nothing about a component already promoted, already used by other contributors' tasks,
and possibly already inside a package a lab has paid for and downloaded. Those three
populations need three different answers and only one of them is reversible.

This is the failure path the wave's centerpiece is missing. A promotion gate without a
revocation path is a gate that only turns one way.

## Scope
In:
- **Revoke as a first-class action** with a recorded reason, actor, and timestamp, moving the
  component to `REVOKED` and removing it from the community catalog immediately. Available to
  the security-review capability (304) and to the component's author.
- **Blast-radius query, before the action.** Show the reviewer what revocation touches: which
  tasks reference the component, whose they are, which listings sell those tasks, which suites
  contain them. Revoking blind is how a gate becomes something nobody dares use.
- **Existing tasks keep working, and get flagged.** A task's image is pinned by resolved digest
  (017, §5.3e), so it continues to run — which is correct, because the alternative is breaking
  contributors' work retroactively on our judgment. It carries a flag visible to its author and
  to any reviewer, naming the revoked component and the reason.
- **Listings are flagged, not withdrawn.** A buyer already holding a package cannot be un-sold,
  and pretending otherwise would be worse than telling them. Notify; do not rewrite history.
  Diagnostics stay valid because they describe measured bytes (§8.4f).
- **Suites are decided, not defaulted.** A benchmark suite containing an affected task is
  surfaced to whoever maintains it with an explicit choice, since silently dropping an item
  changes what the benchmark measures.
- **Scheduled re-review.** 303's proposal is that a scan is valid for its commit and a decision
  resting on a scan older than 90 days re-scans first. Implement the recurring half: re-run the
  CVE check for promoted components against a current feed, and raise a finding rather than
  auto-revoking. A component whose dependency picked up a critical CVE last week is exactly the
  case revocation exists for, and exactly the case nobody notices without a job.
- **Un-revocation is a new intake**, not a state flip — a fixed component is a new commit, which
  §5.4 already says re-enters review.

Not in:
- Notifying buyers by email or any outbound channel. Record the obligation; delivery mechanics
  are outside this wave.
- Automatic rebuilding of affected tasks. That is an authoring decision belonging to each task's
  author.
- Revocation of *tasks*. Different object, different consequences, and the review pipeline that
  owns tasks is P2's.

## Acceptance
```
uv run pytest services/api/tests/test_revocation.py -q
```
passes, including:
- `test_revoked_component_absent_from_community_listing`.
- `test_pinned_task_still_resolves_after_revocation` — the task runs; the image digest resolves.
- `test_revoked_component_flags_dependent_tasks_and_listings`.
- `test_blast_radius_reports_tasks_listings_and_suites`.
- `test_rereview_job_raises_finding_and_does_not_auto_revoke`.
- `test_unrevoke_requires_new_intake`.

```
uv run python -m ge_api.cli component revoke <component> --reason "<text>"
```
prints the blast radius and requires confirmation before acting, and

```
uv run python -m ge_api.cli component rereview --since 90d
```
re-scans promoted components against a current CVE feed and reports new findings without
changing any state.

## Spec gap
**Revocation is entirely unspecified** — §5.4 ends at promotion and re-review of new releases.
Everything above is a proposal, and the two decisions inside it are product decisions rather
than engineering ones:

1. **Flag-not-break.** Pinned tasks keep running after a component is revoked. The alternative —
   breaking every task that used a component we later judged unsafe — is defensible for a
   serious vulnerability and indefensible for a license reclassification, which suggests
   severity should determine the response. That gradation is not modelled here and probably
   should be.
2. **Sold packages are never recalled.** §8.1a defines a package as something a buyer runs with
   stock Harbor and no access to us, which makes recall technically impossible and honesty the
   only remaining option. Worth stating in §8.1a so nobody promises a buyer otherwise.

Write both into §5.4.

## Notes
- `TaskEnvironmentImage` (`services/api/src/ge_api/db/tables/catalog.py:424`) is the join that
  makes the blast-radius query a join rather than a grep — which is 017's stated purpose.
- `AccessGrant` (`db/tables/market.py:108`) is how a delivered package is recorded, and
  therefore how "who already has this" is answered.
- The re-review job belongs with the other recurring services rather than in the request path;
  it is slow, it is periodic, and it must not block a promotion.
