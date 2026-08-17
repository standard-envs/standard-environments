---
id: 204
title: The RFQ acceptance bar — machine-checked at review, delivered on acceptance
spec: "§8.2, §7 'review', §5.2 item 3, §8.1 (delivery), D17"
depends_on: [201, 202, 218]
estimate: M
---

## Context
An RFQ's `verification_*` columns are the whole reason the RFQ is a commercial object rather
than a job post: "'high quality' in a spec document is unarguable after the fact; a
calibration threshold and a required set of criterion kinds are things a submission either
meets or does not" (`services/api/src/ge_api/db/tables/market.py:164`). They are written at
RFQ creation (201) and read by nothing.

Review today is uniform: `decide()` checks the reviewer capability, refuses self-review, and
maps a decision onto a state (`services/api/src/ge_api/services/review.py:203`). A submission
made against an RFQ is reviewed on exactly the same terms as one made against nothing, which
means a lab's stated bar has no effect on what it receives.

This ticket attaches the bar to the review of an RFQ submission, and makes acceptance do the
three things §8.2 says it does: deliver to the lab, credit the contributor, and advance the
RFQ.

## Scope
In:
- A bar evaluator, `services/rfq_standard.py`, that takes a submission and returns per-check
  results against the RFQ's standard:
  - `required_criterion_kinds` ⊆ the criterion kinds present in the task's `tests/` tree.
  - `min_gt_graded_trials` — count of trials for this task version carrying GT grades.
  - `min_calibration_agreement` — the agreement number for this task version.
  - `require_golden_trajectory` — `tasks.has_golden_trajectory` is already a promoted column
    (`db/tables/tasks.py:138`).
  Each check reports `pass | fail | not_measurable`, and `not_measurable` is a distinct
  outcome, not a fail: a calibration threshold on a task nobody has GT-graded is an unanswered
  question, and rendering it as a failure teaches reviewers to ignore the panel.
- The bar is **advisory to the reviewer and blocking on approval**. It surfaces in the review
  payload so a reviewer sees it before deciding, and `decide(APPROVE)` on an RFQ submission
  whose bar has a failing check is refused unless an admin sets an explicit override with a
  recorded reason. An unrecorded override is the thing that makes an acceptance bar decorative.
- Acceptance side effects, in one transaction:
  - `rfq_submissions.state → accepted`, `delivered_at` set, `agreed_price_usd_cents` written
    from the RFQ's price band (the value passed by the reviewer or lab; the band is a
    constraint, not a price).
  - An access grant for the lab with `source = rfq_delivery` (206 owns the grant semantics;
    this ticket is the caller).
  - Ledger entries for the obligation (209 owns the postings; this ticket is the caller).
  - RFQ state recomputed — `fulfilled` when accepted submissions reach `target_volume`.
- **The second `credential_source` enforcement point.** P1 103 checks eligibility at
  submission; §5.3c's rule is about *delivery*, and a task can reach delivery without passing
  through submission again (202's gap 2). Acceptance re-checks that the trials backing this
  version are platform-metered, and refuses to deliver otherwise. Cheap, and it is the check
  that actually protects the promise made to the lab.
- Rejection and changes-requested release the slot back per 201's accounting.

Not in:
- Producing GT grades or computing the calibration number — that is 218, which is why this
  ticket depends on it. Here the bar only *reads* `gt_grades` and `calibration_summaries`
  (`db/tables/grading.py:34` and `:140`). Until 218 lands, every calibration check reports
  `not_measurable`, which is the correct behaviour and is exactly why that outcome is modelled
  as distinct from a failure.
- The grant and ledger mechanics themselves (206, 209). This ticket calls them and must land
  after or alongside; if either is not ready, gate the call behind a service seam rather than
  inlining a half-version.
- Reviewer UI (213/214).

## Spec gap
**Who pays for the evidence the bar requires.** §8.2 lets a lab demand a calibration threshold
and a minimum count of GT-graded trials. GT grades come from humans and calibration comes from
platform-metered trials (§5.3c forbids BYO for anything delivery-bound), so meeting an RFQ's
bar costs money before anyone has been paid. The spec never says whose. Three answers are
available — contributor absorbs it as part of §5's upfront cost, the lab funds an evidence
budget with the RFQ, or the platform fronts it against the accepted price — and they imply
different schemas. Flag it, ship the evaluator, and do not encode a funding model by accident.

Second, smaller: §8.2 says accepted tasks "auto-deliver to the lab", and §8.1 says delivery is
"bundle export + run artifacts". Whether auto-delivery means the grant alone or the grant plus
a materialised package is unstated. This ticket does the grant; 207 does the package.

## Acceptance
```
uv run pytest services/api/tests/test_rfq_acceptance.py -q
```
passing, including:
- `test_bar_reports_missing_criterion_kind` and
  `test_bar_reports_not_measurable_when_no_gt_grades` — distinct outcomes, asserted
  separately.
- `test_approve_blocked_when_bar_fails` — 409 naming the failing check.
- `test_admin_override_requires_a_reason_and_is_recorded`.
- `test_acceptance_grants_lab_access_with_rfq_delivery_source`.
- `test_acceptance_writes_agreed_price_within_band` — outside the band is refused.
- `test_rfq_becomes_fulfilled_at_target_volume`.
- `test_rejection_releases_the_slot`.
- `test_byo_credential_trials_block_delivery_at_acceptance` — the second enforcement point,
  proving a task that slipped past submission as `review_only` cannot be delivered.
- `test_non_rfq_submission_is_unaffected_by_any_bar` — the general queue does not inherit
  RFQ semantics.

```
uv run pytest services/api/tests/test_review_pipeline.py -q
```
still passes unchanged — the bar must not alter the general pipeline's behaviour.

## Notes
- Review service to extend: `services/api/src/ge_api/services/review.py:203` (`decide`),
  `:80` (`transition`), `:250` (`_update_contributor_counts` — accepted counts already feed
  reputation and already promote a qualifying contributor).
- Review router: `services/api/src/ge_api/routers/review.py:214` (`create_decision`),
  `:161` (`get_submission` — the natural place to surface the bar).
- RFQ standard columns: `db/tables/market.py:218-227` plus
  `RfqRequiredCriterionKind:242` and `RfqRequiredApp:257`.
- Calibration inputs: `db/tables/grading.py` — `GtGrade:34` (keyed on
  `(trial_id, criterion_id, grader_id)`), `CalibrationSummary:140` (`agreement_rate`,
  `mean_absolute_error`, `mean_bias`, nullable `task_id`).
- `RfqSubmission.agreed_price_usd_cents` and its non-negative check:
  `db/tables/market.py:290-336`.
- The domain model of the standard: `packages/ge-core/src/ge_core/models/market.py`
  (`VerificationStandard`).
