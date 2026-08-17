---
id: 202
title: Give `ng task submit` a server contract — targets and delivery eligibility
spec: "§4, §8.2, §5.3c (D14), §3.4, §7 'review'"
depends_on: [010, 201]
estimate: M
---

## Context
§4 lists `ng task submit` — "package + push to the platform (RFQ or catalog target)" — and
the spec never says what that call is. The P0 README flags it as gap 5 and deliberately left
it out of that wave. The pieces exist on both ends and do not meet: `POST /bundles` ingests a
bundle (`services/api/src/ge_api/routers/bundles.py:44`), `POST /review/submissions` opens a
review for a task version (`routers/review.py:69`, `SubmissionCreate` takes a bare
`task_id`), and the CLI has `init`, `validate`, `run`, `grade`, `criteria`, `doctor` — and no
`submit` at all (`cli/src/ng_cli/main.py`).

So a contributor's task reaches the platform in two calls with no statement of intent, and
`submissions.rfq_id` — the column that says which RFQ this was built for — can only ever be
set by something that does not exist.

The second half of this ticket is the eligibility check §5.3c specifies and P0 gap 3 says has
no home. BYO-credential trials are self-testing only: "a trial with `byo_*` provenance is
ineligible for delivery or benchmark inclusion, checked at submission rather than trusted."
Submission is precisely where that check belongs, and this is the ticket that creates the
place to put it.

## Scope
In:
- `POST /submissions` (or an extension of `POST /review/submissions` — pick one and say why
  in the PR) taking an explicit **target**:
  - `review_only` — into the general queue, no commercial intent.
  - `rfq` — requires `rfq_id`; the RFQ must be `accepting`, the caller must hold a live claim
    on it, and accepting the submission is what fulfils that claim.
  - `catalog` — declares intent to list on acceptance. Records intent only; the listing
    itself is 205 and is created after acceptance, never before.
  Stored on `submissions` as a `submission_target` enum column plus the existing nullable
  `rfq_id`, with a check constraint that `rfq` implies `rfq_id IS NOT NULL` and the other two
  imply it is null.
- Delivery eligibility, enforced at submit for the `rfq` and `catalog` targets:
  the validity-gate trials backing this task version must be platform-metered. Read
  `credential_source` (added by 013 on `cost_attribution`); a `byo_*` value is a 409 naming
  the offending trial and telling the contributor to re-run platform-metered. `review_only`
  does not require it.
- Idempotency on digest. Submitting the same task version twice is the first submission
  returned, not a second row — `submissions` already has `UNIQUE(task_id)`, so this is about
  turning the IntegrityError into a coherent response rather than a 500.
- `ng task submit` in the CLI: packages the bundle, uploads it, and posts the submission with
  `--rfq <id>`, `--catalog`, or neither (defaults to `review_only`). Refuses locally when
  `ng task validate` has not passed, with the same finding format `task_validate` already
  prints — a network round trip to be told the gate failed is a worse loop than a local
  check.
- Errors a contributor can act on: 409 with the RFQ state, the claim status, or the trial id,
  not "invalid request".

Not in:
- The listing row and catalog surface (205).
- The RFQ acceptance bar and auto-delivery (204).
- `ng component publish` (203) — different artifact, different table, different review.
- Payment.

## Spec gap
Two, both created by writing this contract down:

1. **The spec never says what "catalog target" produces.** §8.1 describes a listing as
   "accepted bundle + price + license", but a contributor submitting speculatively has no
   accepted bundle yet and cannot name a price on a task nobody has reviewed. This ticket
   resolves it as *intent recorded at submit, listing created after acceptance* (205), which
   means the price is set post-acceptance. If the intended design is a price quoted upfront
   and honoured on acceptance, that is a different data model and should be said.
2. **`credential_source` has no writer.** 013 adds the column; §5.3c says the value comes
   from how a run was authenticated, but nothing specifies who sets it or how a claim of
   `platform` is trusted. This ticket reads it and will happily read a lie. The write path —
   set by the runner from the credential it actually injected, never by the client — needs
   its own ticket in the execution wave.

## Acceptance
```
uv run pytest services/api/tests/test_submission_targets.py -q
```
passing, including:
- `test_review_only_submission_needs_no_rfq`.
- `test_rfq_target_requires_a_live_claim` — submitting against an RFQ the contributor has not
  claimed is a 409.
- `test_rfq_target_refused_when_rfq_not_accepting`.
- `test_catalog_target_records_intent_without_creating_a_listing` — asserts zero rows in
  `listings`.
- `test_byo_credential_trial_blocks_rfq_submission` — a task whose gate trials carry
  `credential_source = 'byo_subscription'` is refused for `rfq` and `catalog`, allowed for
  `review_only`.
- `test_resubmitting_same_digest_is_idempotent`.

```
cd cli && uv run pytest tests/ -q -k submit
```
covering: submit refuses when the local gate has not passed; submit sends the right target;
`--rfq` and `--catalog` are mutually exclusive.

```
uv run python -m ng_cli task submit --help
```
exits 0 and documents the three targets.

## Notes
- Submission table and its unique constraint: `services/api/src/ge_api/db/tables/review.py:35`
  (`Submission`, `UNIQUE(task_id)`, `rfq_id` FK at `:64`).
- Submission service: `services/api/src/ge_api/services/review.py:107` (`open_submission`) —
  already takes `rfq_id` as a keyword and already enforces the validity gate and ownership.
  Extend it; do not write a parallel entry point.
- Bundle ingest: `services/api/src/ge_api/services/bundles.py` (`ingest_bundle`), route at
  `routers/bundles.py:44`.
- CLI: `cli/src/ng_cli/main.py` — `task_init:58`, `task_validate:176`, `run:313`, `grade:378`.
  The `Finding` reporting helper is `_report:44`.
- Cost attribution table (where `credential_source` lands per 013):
  `services/api/src/ge_api/db/tables/ledger.py:71`.
- Test fixtures: `ge_api.testing` — `as_user:227`, `write_bundle:232`, `pass_gate:291`.
