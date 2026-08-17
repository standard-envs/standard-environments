---
id: 206
title: Entitlements — access grants as the only answer to "may this lab see it?"
spec: "§8.1 (purchase, access grants), §7.1 category B, D17, §5.5 (free tier)"
depends_on: [007, 205]
estimate: M
---

## Context
`access_grants` is modelled and unused (`services/api/src/ge_api/db/tables/market.py:108`).
It is task-granular with provenance on the grant — `purchase | sample | rfq_delivery` — which
§8.1 calls the one commerce pattern rl-studio got right, and it answers "why can they see
this?" without a join. Revocation is a timestamp rather than a delete, because a lab that lost
access still ran trials and those trials must stay explicable.

Nothing reads it. Today a lab's access to a task is whatever the task read path happens to
allow; 007 replaces that with a visibility predicate keyed on contributor, shares, and admin —
and a lab is none of those. So after 007 a lab can see `listed` and `benchmark` tasks and
nothing else, and a *purchased* task is indistinguishable from an unpurchased one.

This ticket makes the grant the authority: one predicate, applied everywhere a lab can reach
task content, trials, artifacts, or downloads.

## Scope
In:
- `services/entitlements.py` with a single `granted_to(principal)` SQLAlchemy predicate,
  composed with 007's `visible_to` rather than replacing it. Visibility says what exists;
  entitlement says what a lab may *have*. Two questions, two predicates, one composition — a
  merged predicate would make "why can't they see it" unanswerable.
- Grant issuance API used by 204 (RFQ delivery), 205 (samples), and purchase:
  `grant(task_id, lab_id, source, listing_id=None, rfq_id=None)`, idempotent per the existing
  `UNIQUE(task_id, lab_id, source)`, and `revoke(grant_id)` writing `revoked_at`.
- A purchase entry point: `POST /catalog/listings/{id}/purchase` (lab), which creates
  `purchase` grants for the listing's task version, records the obligation in the ledger
  (209), and is refused for `exclusive` until 205's gap is closed. No processor, no payment
  state machine.
- Enforcement points, each with a test: task read + detail + versions, bundle download, trial
  read, trial artifacts, package export (207). Plus a leak canary in the style 007 introduces —
  enumerate the routes a `lab` principal can reach that return task-derived content, and
  assert each applies the predicate.
- Tiering the grant, because sample and purchase differ in what they permit, not only in
  provenance: a `sample` grant allows anatomy view and cached-trial replay (free per §5.5); a
  `purchase` or `rfq_delivery` grant allows export and metered runs. Expressed as a capability
  derived from `source`, not as a second column a caller could set inconsistently.

Not in:
- Money (209) and the export package itself (207).
- Per-seat or per-org modelling. A lab is a user this wave; multi-user labs are a P3 identity
  question tied to the auth decision (D2).
- Rate limits or run quotas on granted tasks (§5.5 metering).

## Spec gap
**Revocation has no meaning after delivery.** §8.1 makes delivery a package export — bundles
are portable by construction, which is the point — and this ticket makes revocation a
timestamp on a row. Once a lab has downloaded a package, revoking the grant removes platform
access and nothing else. The spec never says whether revocation is intended as a licensing
statement (contractual, enforced by law and not by us) or a technical control (which it
cannot be). Say which, in the spec, because it changes what we should tell a buyer — and
because "revoke" in a UI implies a promise the architecture cannot keep.

**Purchase has no entity.** §8.1 says purchase "creates task-granular access grants with
provenance", and §8.8's ledger records obligations. Between those two there is no order, no
quote, no state, and no record of *what was agreed at the time* — the listing's price can
change afterwards, and the grant does not carry the price it was bought at. This ticket
records the price on the ledger entry, which is enough to reconstruct, but a real
`orders`/`purchases` entity is probably owed and is not in this wave's brief.

## Acceptance
```
uv run pytest services/api/tests/test_entitlements.py -q
```
passing, including:
- `test_lab_without_grant_gets_404_for_purchased_task` — existence must not leak, matching
  007's convention.
- `test_purchase_grants_access_and_is_idempotent` — buying twice yields one grant.
- `test_revoked_grant_removes_platform_access_but_keeps_trials_explicable` — the lab's prior
  trials still resolve.
- `test_sample_grant_allows_replay_but_not_export`.
- `test_rfq_delivery_grant_allows_export`.
- `test_every_lab_reachable_task_route_applies_entitlement` — the leak canary; it enumerates
  routes and fails when a new one is added without the predicate.
- `test_grant_constraints_hold` — `purchase`/`sample` require `listing_id`,
  `rfq_delivery` requires `rfq_id` (the table's own check constraints, asserted through the
  service).

```
psql -U ge -d ge -c "select source, count(*), count(revoked_at) from access_grants group by source"
```
after the test corpus run, shows grants under all three sources.

## Notes
- Table: `AccessGrant` (`db/tables/market.py:108`) — unique on `(task_id, lab_id, source)`,
  check constraints `listing_required_for_listing_sources` and
  `rfq_required_for_rfq_delivery`, `revoked_at` at `:161`.
- `AccessSource` is documented at `packages/ge-core/src/ge_core/models/market.py`.
- Read paths to cover: `routers/tasks.py:35` (`list_tasks`), `:127` (`get_task`), `:170`
  (`list_versions`); `routers/bundles.py:95` (`get_bundle`); `routers/trials.py:29`, `:108`,
  `:134` — `_get_visible_trial` at `:153` is the existing seam.
- 007 introduces the visibility predicate this composes with; land after it and reuse its
  canary-test pattern rather than writing a second style of coverage assertion.
- Role dependency for lab-only routes: `deps.py:178` (`Lab`).
