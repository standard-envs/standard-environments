---
id: 103
title: Give `credential_source` a home — BYO trials are ineligible for delivery
spec: "§5.3c, D14, §7.1 category B"
depends_on: [013, 101]
estimate: M
---

## Context
§5.3c settles the policy and then leaves it unimplemented: "a trial with `byo_*` provenance
is ineligible for delivery or benchmark inclusion, **checked at submission** rather than
trusted." The P0 README records the consequence as gap 3 — 013 adds the column to
`cost_attribution`, and the check has no home. This ticket gives it one.

The reason to care is not tidiness. The three tiers exist because results a lab pays for must
be reproducible under credentials we control, and because using someone's personal
subscription to produce work we sell is a place we have decided not to be. A policy enforced
nowhere is a policy we will discover we violated when a customer asks how a delivered
trajectory was produced.

The submission path exists: `open_submission`
(`services/api/src/ge_api/services/review.py`, the `POST /review/submissions` route at
`routers/review.py:63`) already gates on ownership and on the validity gate, and refuses
outright when `ValidityGateResult.passed` is false. It is the correct choke point — it is
just missing this check, and missing the relation the check needs.

## Scope
In:
- `credential_source` as a real enum in `ge_core` (`platform | byo_subscription |
  byo_api_key`), on `cost_attribution` (013's column, promoted from text to enum if 013
  shipped it as text) **and** on the trial itself, so eligibility is answerable without
  joining through a cost row that may not exist for a free replay.
- The relation the spec never states: which trials a submission stands on. A `submissions`
  → trials link (the trials that produced the gate result and any diagnostics attached to
  that digest), so "was this task validated on someone's personal subscription?" is a query.
  Without it there is nothing to check at submission time and the spec sentence is
  unimplementable — see the spec gap below.
- The check itself, in `open_submission`, with a distinct exception type and message from the
  validity-gate refusal. "Your task is not valid" and "your task is valid but was proven on
  a BYO credential" are different problems with different fixes, and collapsing them into one
  403 guarantees a support thread.
- Eligibility is a property of the **delivery target**, not of submission in general: §5.3c
  permits BYO for self-testing and authoring iteration, which is the whole point of D14. So
  a draft submission for ordinary review passes; an RFQ submission (`rfq_id` is not null) and
  a benchmark promotion require platform-metered provenance. Encode that distinction rather
  than blanket-refusing, or the onboarding lever this wave is built on stops working.
- A re-validation path: a contributor told "this needs a platform-metered run" gets an action
  that re-runs the gate on the platform tier rather than a dead end.
- Reporting: `GET /tasks/{id}` surfaces the task version's credential provenance, so a
  reviewer sees it without opening a trial.

Not in:
- Payments, margin, or the ledger split (§8.8, P2).
- Catalog sample generation (§8.1, P2) — same rule applies there and the check should be
  reused, but the surface does not exist yet.
- LiteLLM virtual keys (§5.5, D10). This ticket records *which tier* a run used; minting the
  platform key is separate.

## Acceptance
```
uv run pytest services/api/tests/test_review_pipeline.py -q -k credential
```
passes, including:
- `test_byo_trial_blocks_rfq_submission` — a task whose gate trials carry
  `byo_subscription` is refused on `POST /review/submissions` with `rfq_id` set, with a
  message naming the tier and the remedy.
- `test_byo_trial_allows_ordinary_submission` — the same task submits fine without an
  `rfq_id`. This is the test that keeps D14's onboarding property alive; if it ever gets
  "fixed" to fail, D14 has been undone.
- `test_platform_trial_passes_both`.
- `test_missing_provenance_is_refused_not_assumed` — a trial with `credential_source` NULL
  does not default to `platform`. An unknown tier is a refusal, because the failure mode of
  guessing wrong here is selling work produced on someone's personal quota.

```
psql -U ge -d ge -c "\d cost_attribution" -c "\d trials"
```
shows `credential_source` as a `credential_source` enum, `NOT NULL` on trials with no
default.

```
uv run pytest services/worker/tests/test_ingest.py -q -k credential
```
includes `test_ingest_records_credential_source_from_the_job_spec` — provenance comes from
what we injected, not from anything the trial output claims about itself.

## Notes
- Submission choke point: `services/api/src/ge_api/services/review.py` (`open_submission`,
  the gate check is the block reading `gate = await session.get(ValidityGateResult,
  task_id)`); route at `services/api/src/ge_api/routers/review.py:63`. The docstring there
  already explains why two gates precede a human — this is the third, and it belongs in the
  same place for the same reason.
- `CostAttribution`: `services/api/src/ge_api/db/tables/ledger.py:71`, `litellm_key` at
  `:115`. `CostRecord`: `packages/ge-core/src/ge_core/ports/meter.py:31` — add the field
  there too or the port and the table disagree.
- Ingest writes cost rows at `services/api/src/ge_api/services/results.py:298-306`
  (the `pg_insert(CostAttribution)` upsert keyed on `trial_id`).
- `Submission` table: `services/api/src/ge_api/db/tables/review.py:35`; `rfq_id` is already a
  column there, which is what makes the target-dependent rule cheap.

## Spec gap
**The spec specifies a check with no subject.** §5.3c says the check happens "at submission",
but a submission in §7 references a *task version*, not the trials that validated it — there
is no relation in §7.1 linking the two, and `submissions` has no trial column today. So the
sentence cannot be implemented as written without inventing that relation, which this ticket
does. It should be written back into §7.1.

Second, smaller: §5.3c says `byo_*` is ineligible for "delivery or benchmark inclusion", but
§8.3's benchmark promotion is a *review outcome* (§7.1 visibility rules), not a submission.
So the same rule needs a second enforcement point at promotion that this ticket cannot build,
because promotion has no code yet. Recorded here so it is not lost when it does.
