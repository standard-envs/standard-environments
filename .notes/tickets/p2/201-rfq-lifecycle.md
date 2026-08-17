---
id: 201
title: RFQ lifecycle — states, slot claims, and the two-sided read
spec: "§8.2, §7.1 (category B), §8.1 ('more like this'), D17, VISION_RFC §5"
depends_on: [007]
estimate: M
---

## Context
The RFQ exists as a schema and nothing else. `rfqs`, `rfq_submissions`,
`rfq_domain_tags`, `rfq_required_criterion_kinds`, and `rfq_required_apps` are all modelled
(`services/api/src/ge_api/db/tables/market.py:164-338`) with real constraints — price band
ordered, target volume positive, one task per RFQ — but there is no service, no router, and
`main.py` wires only `bundles, catalog, health, review, tasks, trials`. Nothing can post an
RFQ, nothing can claim a slot, and `RfqState` is an enum no code ever advances.

This ticket makes the RFQ a live object: a lab posts one, contributors claim slots against
its target volume, and the state moves. It stops short of the acceptance bar (204), which is
where the RFQ's `verification_*` columns actually bite.

The slot-claim design is already argued in the table's docstring and is worth restating
because it is the part that is easy to build wrong: claiming is a distinct state from
submitting so target volume can be *reserved*. Without reservation, ten contributors build
the same task and nine of them burn metered runs they paid for out of their own balance
(§5.5). That makes claim accounting a correctness requirement, not bookkeeping.

## Scope
In:
- `services/rfq.py`, shaped exactly like `services/review.py`: one `transition()`, an
  `ALLOWED_TRANSITIONS` table living next to `RfqState` in
  `packages/ge-core/src/ge_core/models/market.py`, and an `IllegalTransition` that carries
  the legal alternatives. Two state-machine idioms in one codebase is one too many.
- Slot accounting. `claimed + submitted + accepted` outstanding rows may not exceed
  `target_volume`. Enforced under concurrency — a `SELECT … FOR UPDATE` on the RFQ row or a
  counter column with a check constraint, not a read-then-write in Python. Two simultaneous
  claims for the last slot must produce one claim and one 409.
- Claim expiry. A claim that never becomes a submission must release its slot. Derive from
  `rfqs.deadline` where set; add `rfq_submissions.claim_expires_at` for the case where it is
  null, and a sweep (a service function, callable from a test — no scheduler this wave).
- `withdrawn` releases the slot; `delivered_at` and terminal states do not.
- Router `/rfqs` mounted in `main.py`:
  - `POST /rfqs` — `Lab` dependency, creates with tags, required criterion kinds, required
    apps, and the flattened verification standard.
  - `GET /rfqs` — contributors see `open` and `accepting` only; a lab sees its own in any
    state; admin sees all. Enforced in the query, per the 007 rule that a missing UI filter
    must not be able to leak.
  - `GET /rfqs/{id}` — same predicate, 404 rather than 403 for a hidden RFQ.
  - `POST /rfqs/{id}/claims` and `DELETE /rfqs/{id}/claims/{claim_id}`.
  - `POST /rfqs/{id}/state` — lab or admin, through `transition()`.
- `POST /listings/{listing_id}/rfq` — the §8.1 "more like this" mini-RFQ: creates a draft RFQ
  owned by the requesting lab, pre-filled from the listing's domain tags and the task's
  domain/difficulty. It is an ordinary RFQ afterwards; nothing about it is special-cased.
- OpenAPI regeneration for `web/src/contracts` is part of the diff (repo rule 8 equivalent —
  the generated client is what `web/` consumes).

Not in:
- Enforcing `verification_*` at acceptance, auto-delivery, and contributor credit — 204.
- Access grants for delivered tasks — 206.
- Any web surface — 213 (lab) and 214 (contributor).
- Price negotiation. `agreed_price_usd_cents` is set at acceptance in 204; this wave writes
  it never.

## Spec gap
§8.2 gives the lifecycle `open → accepting → in_review → fulfilled → closed` but never says
who moves it or what event forces each edge. Two readings of `in_review` are equally
available: *any* submission is in review, or *all* slots are claimed and under review. This
ticket decides, and the decision should be written back into the spec:

- `open` — posted and visible; claims **not** yet allowed (the lab is still answering
  questions).
- `accepting` — lab action; claims allowed. The only state in which `POST /claims` succeeds.
- `in_review` — derived, not manual: entered when outstanding claims reach `target_volume`
  and every one of them has a submission. Claims are closed; review proceeds.
- `fulfilled` — accepted submissions reach `target_volume`.
- `closed` — lab or admin, from any state; releases all outstanding claims.

## Acceptance
```
uv run pytest services/api/tests/test_rfq.py -q
```
passing, and including:
- `test_illegal_rfq_transitions_rejected_exhaustively` — every pair not in
  `ALLOWED_TRANSITIONS` is refused, in the style of
  `services/api/tests/test_review_pipeline.py`'s exhaustive pairing, not three spot checks.
- `test_claim_reserves_a_slot_and_withdraw_releases_it`.
- `test_claims_cannot_exceed_target_volume` — the `target_volume + 1`-th claim is a 409.
- `test_concurrent_claims_do_not_oversubscribe` — two sessions racing for the last slot;
  exactly one wins.
- `test_expired_claim_releases_slot` — sweep frees a claim past `claim_expires_at`.
- `test_claim_refused_while_rfq_is_open` — claims only in `accepting`.
- `test_contributor_cannot_see_closed_rfq` (404) and `test_lab_sees_own_rfq_in_any_state`.
- `test_more_like_this_creates_draft_rfq_owned_by_requesting_lab`.

```
uv run python -c "import ge_api.main"   # router wired
curl -s -H 'X-Dev-User: dev-lab' localhost:8000/openapi.json | jq -r '.paths | keys[]' | grep rfq
```
lists the five RFQ paths.

## Notes
- Tables: `Rfq` (`market.py:164`), `RfqSubmission` (`:276`), `RfqDomainTag` (`:233`),
  `RfqRequiredCriterionKind` (`:242`), `RfqRequiredApp` (`:257`).
- Domain models: `packages/ge-core/src/ge_core/models/market.py` — `RfqState`,
  `RfqSubmissionState`, `VerificationStandard`.
- State machine to copy: `services/api/src/ge_api/services/review.py:80` (`transition`) and
  `packages/ge-core/src/ge_core/models/review.py:46` (`ALLOWED_TRANSITIONS`).
- Role dependencies already exist: `services/api/src/ge_api/deps.py:177-180`
  (`Contributor`, `Lab`, `Admin`, `Reviewer`).
- Router registration: `services/api/src/ge_api/main.py` imports the router list; operation
  ids are derived from handler names (`_operation_id`), so name handlers for the generated
  client, not for the URL.
- Migration head is `e7a2c8b41f36`
  (`services/api/migrations/versions/20260817_2130_environment_images.py:47`).
- 007's visibility ladder includes `rfq_submitted`; a task moving into an RFQ submission is
  where that value gets written. Coordinate rather than adding a second mechanism.
