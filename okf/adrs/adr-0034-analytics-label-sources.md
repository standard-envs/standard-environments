---
type: adr
title: "ADR-0034: Analytics label sources"
description: "Agent answer-key metrics, judge agreement with a reference judge, and model-judged invented claims from SE Analyze."
resource: "services/api/src/ge_api/services/analyze_judging.py"
tags: [adr, analyze, statistics, judging]
timestamp: "2026-12-11"
status: stable
sources:
  - "services/api/src/ge_api/services/analyze_judging.py"
  - "services/api/src/ge_api/services/score_projection.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/regrade.py"
  - "services/api/src/ge_api/db/tables/score_projection.py"
  - "services/api/src/ge_api/db/tables/harbor.py"
  - "services/api/src/ge_api/db/tables/analyses.py"
  - "services/api/src/ge_api/services/analyses.py"
  - "packages/ge-core/src/ge_core/reward_map.py"
  - "packages/plugins/run-analysis/src/scripts/ra_judge_metrics.py"
  - "packages/plugins/run-analysis/src/scripts/ra_check.py"
related:
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/run-analysis-plugin.md"
links:
  - "https://linear.app/standard-environments/issue/STA-111"
---

# ADR-0034: Analytics label sources

## Status

Accepted for [STA-111](https://linear.app/standard-environments/issue/STA-111)
on 2026-12-11. The Analytics research presented alternatives without choosing
one. The orchestrator chose option B (existing reference-judge regrades) and
H1 (SE Analyze's typed invented-claim assessment) following the principal's
instruction to settle outstanding decisions and proceed.

The native agent reward-dimension card shipped in [#3890](https://github.com/davidbzyk/general-environments/pull/3890),
reference-judge agreement in [#3907](https://github.com/davidbzyk/general-environments/pull/3907),
and H1 indexing, typed assessments and status delivery in
[#3909](https://github.com/davidbzyk/general-environments/pull/3909),
[#3894](https://github.com/davidbzyk/general-environments/pull/3894) and
[#3913](https://github.com/davidbzyk/general-environments/pull/3913).

## Context

Agent precision and recall measure the agent's answers against a task's answer
key. Judge precision, recall and ROC-AUC measure agreement between a candidate
judge's scores or verdicts and a reference judge's verdicts. These require
different data. A judge's own reward or derived `trial_outcomes.solved` is not an independent label against
which to evaluate that judge.

The approved read-only production inventory on 2026-12-10 counted:

- 108 scored `trial_rewards` precision rows, 698 recall rows, 83 F1 rows and
  1,377 findings rows. These are dimension rows, not counts of distinct trials.
- 148 runs with non-null grade rewards from at least two grading jobs,
  including 13 with at least three. The query counted distinct jobs, not distinct
  judge identities or comparable judge pairs.
- 88 ready SE Analyze reports. A report may cover multiple attempts; neither
  the count of attempts in the reports nor the count with an explicit
  invented-claim assessment was measured.
- No rows in `gt_grades`, `calibration_points` or `calibration_summaries`.

These counts are the dated inventory from the ANALYTICS-R research, not
coverage guarantees for the metrics below.

## Decision

### Agent precision, recall and F1

Ship these independently of judge metrics. Read scored, present verifier
dimensions from `trial_rewards` for the board's selected trials. A dataset that
emits precision, recall or F1 supplies its own measure; a missing dimension
remains missing. Do not treat a findings count, an overall reward or weighted
recall as ordinary precision or count recall. Where answer-key metrics can be
derived, follow the existing `ra_judge_metrics.calculate` contract (unique
binary scored criteria, matched bugs, submitted findings), preserving its
undefined cases and its distinction between weighted and unweighted recall.
Show coverage of each measure. Do not require labels from a second judge.
The board's half rule decides which dimensions are offered and which run groups
get a bar ("Rules that hide" in `okf/architectures/analyze-board.md`;
[STA-1218](https://linear.app/standard-environments/issue/STA-1218), 2026-12-22):
RandomBench drew 0.67 for all 16 model groups from 3 of 362 tasks.

### Judge metrics: option B

Use the existing `trial_grades` rows, including additional and counted grades,
joined to their grading jobs and grade trials. Reuse the board's authorized
grade read, `analyze_judging.visible_grades`, whose rows with a reward
`analyze_judging.board_judging` summarizes (STA-894). Grade identity comes from
`grade_trial_id` and `grading_job_id`; the launch's backend, model and effort
come from `judge_selectors_for_jobs`. Use those frozen selectors rather than the
current model registry or a guess based on the agent's model.

The reference must be a named judge configuration among the available grades;
there is no platform-wide default judge or implicit consensus. Pair each
candidate with that reference on the same agent output. Use the run root
(`run_trial_id`) and retained regrade lineage to match the source output,
task version and scoring contract. Retained-output references must agree with each
other, as must local evidence digests; the two namespaces are not compared to each
other. Distinct agent attempts, unrelated revisions and grades of unknown judge identity are not pairs. The board's `no judge` label does not identify a reference judge.
Do not pair a judge with itself. A judge configuration is its model and recorded
effort, whatever route reached it (principal, 2026-11-28; STA-1230).
`judge_model_identity` reads the provider registry to name a frozen selector's model
as `<provider>/<slug>` without its route, so a CLI and an API-key route of one model
at one recorded effort are not paired with each other. Antigravity, OpenRouter,
CheaperInference and Gradiated judges keep their own prefix, so they stay apart from a direct
route. Missing, errored or non-finite rewards do not supply labels. A grade that counts toward the leaderboard is not necessarily
the reference grade.

As in the current judging summary, average repeated usable grades of the same
judge configuration on the same run. Each comparable run supplies one
candidate-score/reference-score pair, not one observation per regrade job.

Use the board's existing `PASS_LINE` (0.5 inclusive) on the mean reference
score to define the positive class, and the same line on the mean candidate
score for its predicted class. Since 2026-12-23 (STA-1513) a mean up to 1e-9 under
the line is on it, because of float rounding. Here "pass" is this analytics threshold, not
the dataset's leaderboard solved rule.

- Precision is TP / (TP + FP); recall is TP / (TP + FN). TP counts runs
  both judges pass, FP runs only the candidate passes, and FN runs only the
  reference passes.
- ROC-AUC is the probability that the candidate ranks a reference-positive run
  above a reference-negative run, with half credit for ties, scores within 1e-9
  included (STA-1513). Compute it from
  the paired candidate scores and reference classes using the pinned SciPy
  Mann-Whitney U statistic divided by the product of the two class counts.
  Do not threshold the candidate score for AUC.

A zero denominator makes the corresponding metric unavailable; AUC requires
both reference classes. Report the named reference, threshold, pair count and
positive and negative reference counts with the values. Use the label
"agreement with a reference judge", not judge accuracy or ground truth. Shared
model biases and the selection of runs for regrading can inflate agreement.

No new regrade, automated calibration run or human labeling is authorized.
If no comparable pair is already available, the metric is unavailable.

### Hallucination rate: option H1

Use SE Analyze's existing report process. An invented claim is an assertion in
an agent's final answer or deliverable that the recorded source or trajectory
contradicts or, where enough relevant evidence is retained, fails to support.
An incomplete trace alone does not establish invention. Not every Tier 3
failure is an invented claim, and a passing grader score does not prove that
the output contains none.

Extend the normal per-attempt typed report with an `invented_claim` assessment:
true for a finding of invention, false for an assessed output with none,
and null when the evidence does not permit a judgment. A positive finding
carries the claim, what the source says and the retained evidence locators,
following the existing failure evidence shape. Validate the field in the
report's existing typed-block validation. This is the analyst model's
judgment, not a verified fact label.

Use an indexed projection of the report at publication, with one assessment
per report and execution identity. Retain the analysis ID, manifest digest,
validated attempt-to-trial identity, field/schema version, analyst model and
producer version, assessment and evidence locator. The report remains the
source of the finding; the index is derived, not a replacement for its files.
Old reports without a compatible explicit assessment are unknown; neither a
Tier 3 count nor an empty failures list is a negative label. Do not rerun old
reports or infer a label by searching their prose.

For each scored attempt in the board's scope, use its newest eligible explicit
assessment from reports the viewer may read (stable report ID breaks equal
publication-time ties). Do not count multiple reports of one attempt as
multiple attempts; a null assessment supplies no label. The rate is
`true / (true + false)`; show that denominator and the count of scoped
attempts without a usable assessment. When the denominator is zero the rate
is unavailable. The half rule decides which run groups get a bar, over their
scored attempts, and hides the card while none passes (STA-1218). Label this model-judged hallucination (invented-claim) rate on
analyzed attempts only, not a rate over all agent trials. The 88 ready reports
in the inventory do not determine its denominator. Analyzed runs may be
selected for failures and are not a representative sample of the benchmark.

No standalone detector, new analysis trigger or backfill invocation is
authorized. Add the field to normal SE Analyze runs users would already run.
Existing compatible assessments can be indexed without another model call.

### Delivery and access

Reuse the shared Analyze board pipeline for public datasets and custom
benchmarks. Judge pairing uses the existing per-viewer judging read, which
requires both the grading job and grade trial to be visible. For H1, apply
the existing analysis readers' report, attempt and evidence access checks,
including the round-metric restriction. Neither private grades nor a report's
private metrics may affect a shared part accessible to an unauthorized
viewer. Keep report-derived statistics current on existing publish, access
and removal events, not polling.

## Alternatives considered

- Pair programmatic checks with judged criteria: objective labels where the
  task supports them, but the dated inventory found overlap on only 18 trials
  and did not establish comparable individual criteria.
- Reference consensus or fresh reference regrades: costs new evaluations or
  needs larger overlap. The current decision uses only existing grades.
- SE Analyze blind own-score as a judge label: an analyst score, not a
  reference grade over the same regrade pipeline.
- Human preference votes or gold annotations: preference votes are relative,
  not per-run pass labels; hand labeling was ruled out on 2026-11-30.
- Local NLI or a dedicated groundedness judge: new detector infrastructure
  or per-trial model spend. Deterministic trajectory checks cover narrower
  claims and are not a substitute for the chosen groundedness assessment.

## Consequences

The shipped cards and indexing apply these contracts across the board types;
missing labels, repeated grades and reports, class boundaries, access restrictions
and coverage remain part of their behavior. Derived answer-key metrics remain
separate work. The ADR itself changes no application code or data.
