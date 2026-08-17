---
id: 218
title: GT grade capture and the calibration report — the number a lab is buying
spec: "§5.2 item 3, §3.3 (gt-grades.json), §7.1 category B, §8.2 (verification standard), §8.3 (reputation)"
depends_on: [106]
estimate: M
---

## Context
§5.2 calls this the moat, and states the claim plainly: "Harbor computes rewards; **nobody
upstream measures whether the grader is right.** That number is what a lab is actually
buying." §8.1a sells it as one of the four artifacts that make a package worth more than its
files — "the grader agrees with humans at X%".

The tables are built and argued (`services/api/src/ge_api/db/tables/grading.py`): `gt_grades`
keyed on `(trial_id, criterion_id, grader_id)` — "had we invented our own grading taxonomy,
judge-vs-GT agreement would not be computable at all" — plus `calibration_points` for the raw
pairs and `calibration_summaries` for windowed aggregates, split because "an agreement number
that cannot be drilled into is a number nobody trusts".

Nothing writes any of them, and this wave has already made that a live problem rather than a
future one: 204's RFQ acceptance bar reads `min_calibration_agreement` and
`min_gt_graded_trials`, so without capture every RFQ's calibration check reports
`not_measurable` forever. 212's contributor reputation reads `calibration_score`, which has no
writer. Both were about to depend on a number nobody computes.

P1 confirmed this is unowned by their wave and pointed at the one dependency that matters:
**calibration joins on rewardkit's per-criterion ids, and those land in P1 106** — today
`trial_rewards` is per-dimension only, which is too coarse to join `gt_grades` against.

## Scope
In:
- GT capture API: a grader submits per-criterion scores for one trial. Criterion ids come from
  106's stored `reward-details.json` entries and are **used verbatim** — never normalized,
  never prefixed; the moment we decorate them the join stops working (the table's own warning).
  Scores are validated against the criterion's type: binary criteria accept 0.0 or 1.0 only
  (already a check constraint), likert accept the normalized 0–1 range rewardkit emits.
- Capture rules that protect the signal, not just the schema: a grader may not grade a trial of
  their own task (the same reasoning that stops self-review in
  `services/api/src/ge_api/services/review.py:221`), grading requires `CAN_REVIEW`, and a
  second grade by the *same* grader on the same criterion is a conflict while a second grade by
  a *different* grader is inter-rater signal.
- Calibration point derivation: on GT capture, join the judge's per-criterion score for that
  trial and write a `calibration_point`. Derived at capture rather than computed on read, so
  the pair is fixed against the scores as they were.
- Summary computation over a window, per criterion, optionally grouped by task or contributor:
  `agreement_rate` for binary criteria (accuracy), `mean_absolute_error` for likert, and
  `mean_bias` as the signed mean of (judge − GT) — "a judge that is consistently generous is a
  different, and more dangerous, failure than one that is merely noisy".
- Report API: agreement per criterion with a drill-down to the disagreeing pairs, which is the
  half a criterion author actually opens. Plus the two consumers this wave already has —
  204's bar reads a task-scoped summary, 212 reads a contributor-scoped one.
- The `gt-grades.json` sidecar §3.3 specifies, so a trial's human grades travel with the trial
  and can be shipped in a package (207) rather than living only in our database.

Not in:
- The grading UI. `web/src/modules/grade-panel/` is the natural host and its module contract
  is downstream of §6.4's design phase; capture is API-first this wave.
- Recomputing rewards, or any second opinion about what the judge scored. We record agreement,
  we never overwrite a judge score.
- Judge improvement loops. Measuring the grader is the deliverable; acting on the measurement
  is a later product decision.
- Inter-rater adjudication workflow (see gap 2) — the data is captured, the resolution UI is
  not.

## Spec gap
1. **Nobody is assigned to grade, and §8.2 lets a lab demand grades anyway.** An RFQ can
   require `min_gt_graded_trials` and a calibration threshold; §5.2 describes the loop and
   never says who performs GT grading, how trials are sampled for it, or who pays for the
   human time. This is the same funding hole 204 raises about evidence, seen from the supply
   side, and the two should be answered together.
2. **Two graders, one truth, no rule.** The table deliberately permits multiple graders per
   criterion and calls that "a signal we want (inter-rater agreement), not a conflict to
   reject" — but nothing says how multiple GT scores combine into the number a lab is quoted.
   Mean? Adjudicate? Report both? This ticket keeps **every** grader's pair as its own
   calibration point and reports inter-rater disagreement as a separate data-quality figure,
   because collapsing to a mean would hide the case where the humans disagree more than the
   judge does — which is the most important thing the number could tell you. Confirm.
3. **Scale alignment is assumed, not specified.** Rewardkit normalizes likert scores; GT scores
   must be recorded on the identical scale or the agreement number is meaningless in a way
   that looks fine. Neither §5.2 nor §3.3 says so. Enforced here, and worth a sentence in the
   spec.

## Acceptance
```
uv run pytest services/api/tests/test_calibration.py -q
```
passing, including:
- `test_gt_grade_joins_reward_details_criterion_ids_verbatim` — a grade whose criterion id does
  not appear in the trial's stored per-criterion results is refused, loudly, rather than
  silently never joining.
- `test_binary_criterion_rejects_half_scores` (the existing check constraint, through the API)
  and `test_likert_scores_must_be_normalized`.
- `test_contributor_cannot_grade_their_own_task`.
- `test_same_grader_twice_is_a_conflict_second_grader_is_signal`.
- `test_calibration_point_written_on_capture_with_judge_score_of_record`.
- `test_binary_summary_reports_accuracy_and_likert_reports_mae`.
- `test_mean_bias_is_signed` — a consistently generous judge and a noisy one produce different
  numbers.
- `test_summary_is_unique_per_criterion_window_and_grouping` — including the ungrouped rows,
  which is what the `NULLS NOT DISTINCT` constraint exists for.
- `test_report_drills_into_disagreeing_pairs`.
- `test_rfq_bar_reads_a_real_agreement_number` — the 204 integration: with grades present the
  calibration check resolves to pass/fail instead of `not_measurable`.

```
psql -U ge -d ge -c "select criterion_id, n_points, agreement_rate, mean_absolute_error, mean_bias from calibration_summaries order by n_points desc limit 5"
```
returns populated rows after the fixture run — exactly one of `agreement_rate` and
`mean_absolute_error` set per row.

## Notes
- Tables, all present and unused: `db/tables/grading.py:34` (`GtGrade` — unique on
  `(trial_id, criterion_id, grader_id)`, `is_binary` check, `confidence` range), `:98`
  (`CalibrationPoint` — note `model_name` is the *graded* trial's model, not the judge's, and
  confusing them "makes every calibration report wrong in a way that looks plausible"), `:140`
  (`CalibrationSummary`).
- Per-criterion judge scores come from P1 106. Until it lands there is nothing to join to:
  `db/tables/harbor.py:238` (`TrialReward`) is per-dimension. 106 already asserts the join
  property from its side (`test_criterion_ids_join_to_gt_grades`), so this ticket's job is to
  keep the ids intact on the way in — 106 stores rewardkit's ids **verbatim**, and any
  normalizing, prefixing, or slugifying here produces a join that silently returns nothing
  rather than erroring. That is the failure mode this whole feature dies of quietly.
- Self-review precedent to mirror: `services/api/src/ge_api/services/review.py:221` — and its
  reason is this ticket's reason: "judge-vs-GT agreement is worthless if the GT came from the
  person being measured".
- Capability check: `deps.py:180` (`Reviewer`), `ports/identity.py` (`Capability.CAN_REVIEW`).
- Consumers in this wave: 204 (`verification_min_calibration_agreement`,
  `verification_min_gt_graded_trials` — `db/tables/market.py:218-227`) and 212
  (`contributors.calibration_score` — `db/tables/identity.py:107`).
- §3.3 puts `gt-grades.json` beside `reward.json` in the trial directory as one of the two
  files that are ours rather than Harbor's; keep that shape so a package can carry it.
