---
type: concept
title: "GE Analyze private-run arithmetic audit"
description: "Recorded cost and token reconciliation, calculation checks, and billing limitations."
status: draft
tags: [observability, evaluation]
sources:
  - resource: "web/src/data/observability.ts"
  - resource: "web/src/data/run-observability.ts"
  - resource: "web/src/data/analysis-stats.ts"
related:
  - "okf/strategy/ge-analyze-implementation.md"
depends_on: []
---

# GE Analyze private-run arithmetic audit

2026-10-12. Read-only API audit of Public Code Review. Each group has 12 jobs and 12 unique trials; no duplicated trial IDs. Amounts below are USD, with no cents/dollars conversion.

| Run | Indexed cost USD | Input | Output | Cached input | Wall seconds | Median seconds | p95 seconds |
|---|---:|---:|---:|---:|---:|---:|---:|
| 5414046e | 9.714900500 | 43798863 | 999364 | 0 | 9918.352 | 806.141 | 1910.133 |
| 7bc32c0b | 0.018589452 | 383169 | 5594 | 350592 | 3140.577 | 260.379 | 412.666 |

Each measured field above has 12/12 indexed-trial coverage. Input includes cached input; cached tokens are never added a second time. Wall duration includes setup and grading, not just model response latency. The browser uses millisecond timestamp precision; this audit uses Python microseconds, explaining sub-millisecond differences.

Haiku costs come from model_gateway_snapshot and range from $0.0146011 to $2.2251122 per trial. DeepSeek costs come from harbor_context and range from $0.000352896 to $0.002845608. The small numbers are present in the API records, not produced by a dashboard unit conversion. This does not verify the underlying provider price or invoice. A sampled DeepSeek result.json was unavailable through the artifact endpoint, and retained Haiku traces lack final cost; independent billing reconciliation remains unverified.

Both groups have six scored-zero attempts and six execution failures. Failed or ungraded attempts are excluded from mean reward. Paired rewards compare the six shared immutable scored task IDs. Resources include failed attempts and must not be interpreted as successful-task efficiency.

Reviewed formulas: per-run measured subtotals; scored-only reward mean; per-task mean across scored repeats; criterion means over recorded scores; linearly interpolated duration quantiles; input/output/cache separation; trace tool-call counts excluding copied context; per-turn means with changing sample sizes; per-run peak normalization; token shares by outcome; exact-label analysis counts once per execution.

Fixed: total-token cards now sum input + output only on the same attempts with both measurements, rather than combining differently covered cohorts. Cost source tables show the recorded numerical value. Missing metrics stay unknown; zero remains a measurement.

GE Analyze is separate: the referenced report contains 240 execution rows, 184 recorded passes, 52 agent_wrong_output classifications, three infra_error classifications and one task_authoring_issue. Those are saved analyst/report facts, not live execution failure counts. Its model/producer/date identifies the analysis, and its token usage must not enter benchmark-execution costs.


## Answer-key rates

Read the retained `rubric-codex-luna/vo-t02__25SC4BU/verifier/reward.json` and
`reward-details.json` in the private code-review workspace. The rubric's recall
criteria use numeric `value`, under the `rubric.recall` wrapper. Four criteria score
1 out of 13; `findings` is 6 and recorded weighted recall is 0.3529. The new extractor
reproduces precision 4/6, count recall 4/13, conventional key F1 8/19, and the
weighted-recall harmonic score 0.461503253. These figures do not describe the broken
prototype runs. No new judge call or evaluation was launched for this audit.

Configuration cohorts now include the frozen job fields exposed by the existing
API, separating execution lane from observed Harbor environment. Saved and indexed
projections share field-difference tests; nested map ordering does not create a
new cohort, while array order remains significant. The recorded cost and token
arithmetic above is unchanged; these checks do not establish provider billing.

Outcome parity uses the API's effective exception field: admitted timeout grades
have that field cleared by ingestion. An uncleared exception excludes the execution
from scored means while retaining its recorded reward and resource measurements.

## Per-task resource formulas (2026-10-13)

The panels this section describes were removed with the per-run Metrics view on 2026-10-27,
and so were `metricMean`, `metricTotal`, `metricSummary`, `tokenMix` and `cacheHitRate`.
On 2026-12-11 (STA-801), `fiveNumber` was removed alongside the deleted legacy chart components
in `observability-charts.tsx`; `completeValue` (Export) and `quantile` remain.
Summary cards and the Cost, Time and Tokens panels now report means per execution,
not run totals: `metricMean` divides by executions whose measurement is complete
(`covered == eligible`, read through `completeValue`) and shows n/N. A partial sum,
such as trace tokens recorded on some steps only, counts as unmeasured in every
per-execution figure: means, token totals, cache hit rate, distributions and scatters. Totals remain in the Total cost tab and the run summary. Token usage averages
over executions with both input and output; it splits not-cached input (input −
cached) from cached input only when every such execution reports cached tokens and
cached ≤ input, otherwise it shows input whole. Cache hit rate pools Σcached ÷ Σinput
over executions recording both, so an execution with more input weighs more. Box plots
use linearly interpolated p25/median/p75 (`fiveNumber`). Agent time is
`agent_execution` finished − started, or the sum over the `step_results` that started an agent, with per-step
coverage; on run `2e58999a` it averages 1,700.52 s against a 2,015.15 s median trial
time. Turns are model steps per readable trace. `tool_calls` counts recorded ATIF
call objects (the version-1 unit); the unwrapped Codex `exec` count is `inner_tools`.
Total cost coverage counts only executions whose cost is complete. Quality is what the
grader recorded: each scored reward dimension is a per-trial `reward:<dimension>` value,
averaged over the trials that recorded it (`metricSummary`); nothing is derived from an
answer key.

## Compact trace transport

Chart transport now uses batched indexed records and server-side compact trace
projections. The extraction retains the existing per-turn, copied-context, tool-call
and coverage formulas. Shared tool-use fixtures cover code-mode and shell counts.
Recorded step order controls concatenation; a missing declared step keeps aggregate
turns unavailable while retaining readable step counts. Under additive schema version 1
(`web/src/data/observability.ts`, STA-2224), `trace_steps`, `trace_metadata`, `steps`,
`detail` and top-level `action_counts`/`action_types`/`exit_codes` retain optional ATIF
v2.0 fields while ATIF v1 rows remain unchanged; `run-observability.ts` passes indexed
`n_cache_write_tokens`, `n_reasoning_tokens`, `ttft_p50_ms` and `ttft_p90_ms` into
`metrics` and preserves covered indexed values during `enrichTrace` rather than letting
trace projections overwrite them. This change does not re-audit the historical amounts
above or establish provider billing.

## Evaluation statistics (2026-10-22)

`analysis-stats.ts` feeds the export's summary files. Formulas:

- A counted run passes, at the default line of 1, on its task's pass verdict (`solved`, from
  the reward map), else on `reward >= 1`; a moved line compares the mean `reward` to it,
  and one up to 1e-9 under the line passes, as on the board (STA-1513).
  Reward verdicts in judge consistency follow the same rule.
- pass@k per task is 1 − C(n−c, k)/C(n, k) (Chen et al. 2021), as a running product;
  pass^k is C(c, k)/C(n, k) (Yao et al. 2025). A configuration's value is the mean over
  its tasks, at one k: the fewest counted runs on any of its tasks.
- A configuration's mean pass rate and mean reward are the mean over its scored tasks of each task's
  own mean, as on the board; a pair's delta is the mean over shared tasks of the candidate's task
  mean minus the baseline's (STA-1299).
- Each round (one run group's repeat ordinal) yields one pass rate and one mean reward over the tasks
  counted in every round; the estimate is the mean of rounds with sample SD (n − 1), SE = SD/√n and a
  95% Student's t interval at n − 1 degrees of freedom.
- A comparison's round figures are Welch's t on the two sides' per-round values over the tasks counted
  in every round on both: SE = √(s²a/na + s²b/nb), Welch–Satterthwaite degrees of freedom, 95% interval.
- Both kinds of round figure are empty when their tasks are under half of the scored, or shared, ones.
- Judge consistency treats an agent output judged n ≥ 2 times as one example: flip rate is
  the share with more than one verdict, pairwise disagreement averages 2s(n − s)/(n(n − 1))
  for s passes, and pairwise delta averages the mean |difference| of repeat rewards. A
  criterion's verdict is a pass at full marks on that criterion. Since 2026-10-23 another
  judge's grading of an output (`grading_purpose = "additional"`, `report.gradings`) is one
  more judging of it here and nowhere else; it never enters a rate, mean or count.
- A judge is named by `judgeName` as "backend · model · effort", the same name the trial
  page shows, so two efforts of one model are two judges in every table below. It passes
  backend and model text through `displayModelName`, which hides `openai/byok/` in the
  displayed label. `judgeMeans` groups on the recorded backend, model and effort, so this
  display rule does not change aggregation identity. A judge that sent no effort
  (`provider_default`) reads `default effort`, one name for one setting, so no table prints
  the raw word (2026-11-09).
- A grading of a replaced slot attempt is left out, like the attempt itself; a grading of
  a job whose slots span several targets names no target (`additionalGradingRows`). A slot
  an operator Regrade now holds still takes gradings of its root trial, since the Regrade
  re-judged that same output (`graded_trial_of` names the root, `_regraded_trials`). A
  completed round's snapshot, and the explicit trial set a leaderboard row reads, carry
  their members' added gradings the same way (`_member_snapshot_sources` and
  `_resolve_target`, both through `_with_member_gradings`); they are gradings, never members,
  and a member's sibling trials in the same job stay out of the set. A member that is a
  replacing regrade reads the gradings of its root, where `retry_grading_job` points them
  (`_graded_by`).
- In `executions.csv` a grading's row keeps its slot's requested target, but its
  `judge_*` columns name the judge that graded it. Queuing judges refetches Analyze's
  snapshots, which poll every 10 s while `gradings_active` counts one still queued or running
  (`_added_gradings` lists a grading's job by status whether or not it has a trial, so a
  grading that failed before Harbor wrote one still shows).
- By judge drops a replaced attempt but keeps the launch judge's grade of an output a
  current operator Regrade re-judged (`judgedRows`).
- By judge (`judgeMeans`) is the plain mean reward of one judge's scored grades of a
  configuration's runs. `judge_means.csv` exports the shortened label beside the recorded
  `judge_backend`, `judge_model` and `judge_effort` fields, so routes with identical labels
  remain distinguishable. Self-preference (`selfPreference`) was deleted on 2026-10-27 with
  the per-run Metrics view that showed it.
- t quantiles are exact at df 1 and 2 and use Hill's 1970 algorithm 396 otherwise
  (fractional df for Welch), with Acklam's normal quantile.

Checked against scipy 1.14.1 in `analysis-stats.test.ts`: `stats.t.ppf(0.975, df)` at
df 1, 2, 4, 9, 30, 1000 and 7.3 to three decimals, a three-round interval, and
`ttest_ind(equal_var=False)` delta, df and interval. pass@k and pass^k are checked against
closed-form binomials. The rounds are reruns, so their spread mixes agent and judge
randomness; no re-judging run separates the two.
