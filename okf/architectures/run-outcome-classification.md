---
type: architecture
title: "Run Outcome Classification"
description: "How a trial's outcome is decided at ingest (scored, no_answer, failed attempt, void) and how a run group partitions it along the task and trial axes without double counting."
resource: "packages/ge-core/src/ge_core/harbor/attempt_outcome.py"
tags:
  - architecture
  - run-groups
  - ingest
  - outcome-truth
  - failure-fidelity
timestamp: "2026-09-07T23:14:25Z"
status: stable
sources:
  - ".notes/tickets/functional/done/166-run-group-outcome-truth-and-drilldown.md"
  - ".notes/tickets/functional/done/182-infrastructure-failure-retry-policy.md"
  - resource: "services/api/src/ge_api/services/results.py"
  - resource: "services/api/src/ge_api/services/run_groups.py"
  - resource: "services/api/src/ge_api/services/attempt_outcome_backfill.py"
  - resource: "services/worker/src/ge_worker/service.py"
verified:
  by: "codex/benchmark-rubric-score"
  at: "2026-09-07T23:14:25Z"
  method: "135 API and 78 web regressions; real trial browser shows 0.71 with raw reward 0; DB read-only"
  status: pass
stale_after: "2027-09-04"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/platform-gateway.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
covers:
  - "services/api/src/ge_api/cli.py"
  - "web/src/modules/verifier-panel/module.tsx"
  - "services/api/openapi.json"
  - "services/api/src/ge_api/services/trial_analysis.py"
  - "services/api/src/ge_api/services/runs.py"
  - "services/api/src/ge_api/services/trial_policy.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
  - "services/api/src/ge_api/routers/runs.py"
  - "web/src/data/dataset-client.ts"
  - "web/src/app/(app)/benchmarks/[[]id]/benchmark-detail.tsx"
  - "services/api/src/ge_api/services/reward_policy.py"
  - "packages/ge-core/src/ge_core/harbor/attempt_outcome.py"
  - "services/api/src/ge_api/services/results.py"
  - "services/api/src/ge_api/services/attempt_outcome_backfill.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "packages/ge-core/src/ge_core/harbor/reward_details.py"
  - "services/worker/src/ge_worker/ingest.py"
  - "web/src/data/runs-client.ts"
  - "web/src/data/runs-hooks.ts"
  - "web/src/data/hooks.ts"
  - "web/src/data/trial-stream.ts"
  - "web/src/app/(app)/runs/runs-activity.tsx"
  - "web/src/app/(app)/runs/runs-surface.tsx"
  - "web/src/app/(app)/runs/runs-table.tsx"
  - "web/src/app/(app)/runs/stage-tone.ts"
  - "web/src/app/(app)/runs/run-link.ts"
  - "web/src/app/(app)/tasks/[[]id]/workbench.tsx"
---

# Run Outcome Classification

Harbor reports a job as succeeded when its pipeline ran. That is not the same
as "the agent answered and the grader judged it". Ticket 166 introduced one
classification, decided once at ingest and read everywhere else, so the run
list, the run-group panel, the trial page and the persisted rows all agree.

## The classification (decided at ingest)

`ge_core.harbor.attempt_outcome` reads the trial document and its evidence:

| Outcome | Meaning | Where it shows |
| --- | --- | --- |
| scored | the verifier produced reward dimensions | reward rows `scored` |
| scored + `no_answer` | the verifier scored **0** without judging because the agent gave no output (every retained detail has an explicit numeric 0, an empty criteria list, and a string note saying "judge not invoked"); mixed graded/unjudged or incomplete details never classify the whole trial as `no_answer` | `score_reason = no_answer`; "no answer" chip |
| failed attempt (agent) | the agent phase finished without one model call (`agent_no_model_calls`), the VM raised before the run (`agent_environment_error`), or an image could not be pulled (`environment_image_unavailable`) | `_ge_attempt_outcome = failed`; reward rows rewritten to `errored` / `agent_failed` |
| failed attempt (verifier) | the judge could not grade (`verifier_not_scored`, `judge_credential_unusable`) | same, phase `verifier` |
| void | Harbor raised and no reward exists | `exception_type` set, reward null |

Rules that keep it honest:

- **Unknown proves nothing.** Zero usage counters conclude "no model calls"
  only when every counter is present and zero, or when the gateway's own
  count of *answered* requests for the job is zero. A request the provider
  refused (`failed_requests`) reached no model and is not evidence.
- **Gateway evidence is job-scoped; gateway cost is owned by one trial.** The
  gateway meters a job key. Every trial of the job reads the job's request
  count as evidence that a model was reached (so a multi-round job with
  zero-counter harnesses is not failed wholesale), but tokens and spend are
  merged into a trial only when the job has exactly one.
- **A failed attempt's numbers are retained, not scored.** The verifier's
  values stay in the document; the reward rows become `errored` with kind
  `agent_failed`, and an aggregate reward-error sidecar for the same
  dimension is redundant, never a conflict.
- **Every failure detail is scrubbed** before it is persisted or shown.
- **The job follows its trials.** A Harbor-succeeded job whose every trial
  failed its attempt is demoted to `failed` at that attempt's stage, using
  the first trial by start time.
- **Outcome and retryability are decided separately.** `_record_terminal_failure`
  sets `failure_stage`/`failure_reason` as above, then narrows
  `failure_retryable` through 182's retry-policy registry
  (`ge_core.retry_policy.RETRY_POLICY_REGISTRY`): a runner-reported reason
  (e.g. `capacity_unavailable`) is retryable only where the registry names
  it for that stage, and a runner may narrow that decision (report `False`)
  but never widen it. A job demoted by its own attempts keeps Harbor's
  attempt-level `retryable` bit verbatim -- a different vocabulary and trust
  boundary than a runner's infrastructure-failure reason.

## Two axes, never summed

A run group reports two partitions of the same children:

- **Task axis** (`progress`): jobs by status. `failed_count` counts jobs,
  including jobs that never produced a trial (capacity, configuration) and
  jobs demoted by their trials.
- **Trial axis** (`attempts`): trials by outcome (`scored`, `no_answer`,
  `failed`, `void`, `unscored`). `complete_count` is their sum; `total_count`
  is the planned trial count.

A demoted job appears in both axes once each. The UI shows each axis's own
failed count and never adds them. Drill-down from a child or a lineage entry
goes to the exact run (`/tasks/<task>?job=<job>`), and a lineage chip is toned
by the execution's status, not by current/replaced.

## Run-facing projection

The API run service projects retained trial IDs and reward summaries. Shared
`trial_policy.py` excludes a predecessor only after a successful retry has
produced a replacement trial. `reward_policy.py` prefers the recorded `mean_score` for display, then
`reward`, then the highest remaining scored dimension. Run summaries select
each retained trial first and then take the best displayed score. This presentation policy does not recompute Harbor metrics.

Completed-trial analysis readiness, launch, and result lookups load the retained
source job through one loader (`_load_job` in `trial_analysis.py`) that reloads the
row with its credentials and gateway route in a single awaited query, so an expired
identity-map instance never lazy-refreshes under asyncpg (PR 238). A gateway-routed
source job is reported `unsupported_route`; a job without a retained model, `model_unknown`.

## Backfill

Trials ingested before the classification existed keep their stored document.
`ge-ingest attempt-outcome-backfill [--dry-run] [--job-id] [--limit] [--after
<trial-id>]` applies `classify_agent_phase` to those documents (agent phase
only: verifier stdout was not retained), rewrites their scored rewards to
`errored`, and is idempotent. Pages are keyed on `trial_id`: a bounded run
prints the `--after` cursor for the next page, because scored trials never
gain the outcome key and would otherwise pin `--limit` to the same first page.
It was run once for the d29caaad group that motivated the ticket.

## Evidence status — 2026-09-05

This is the implemented ingest and presentation contract, not an assertion that
every historical row has been reclassified. Backfill scope and retained evidence
remain explicit. Gateway attribution across trials/phases and harnesses that
under-report usage remain follow-up work in private Tickets 174 and 177. A
schema-check verification label does not prove a new live run.


## Benchmark completed-grade results (2026-09-07)

The benchmark Tasks view shows one row per completed graded job, with date,
model, harness, best primary grade, retained trial count, recorded cost, and
links to each retained trial. It no longer mixes recent activity into results
or combines jobs into a model/harness leaderboard. A real graded zero remains
visible; a no-answer zero does not establish a completed grade.

`completed_graded_run()` in `trial_policy.py` is shared by dataset
`scored_run_count`, membership `run_count`, and opt-in `/runs?graded_only=true`.
The generated OpenAPI contract exposes this optional filter with a default of
`false`, preserving the all-status Runs API for existing callers.
It requires a succeeded Harbor job with at least one authoritative trial and
no incomplete authoritative trials. The count of all persisted trials must also
match Harbor's positive `n_total_trials`, so unreadable or quarantined results
cannot disappear from the completeness check. Superseded trials count toward
this inventory but are excluded from displayed grades. Each retained trial must have finished,
carry eligible grade provenance, have no exception or failed/no-answer
classification, and carry an explicit
scored primary `reward` with no errored reward dimensions. Filtering precedes
pagination and composes with the existing caller visibility policy. Missing
historical evidence is not inferred from a numeric zero or rewritten here.

Eligible grade provenance includes host/batch-attested trials and
`legacy_unverified` CLI task-run imports whose durable `CliJobImport` record
matches the job, source trial, and canonical task. The principal clarified that
completed CLI grades belong on benchmarks without requiring receipt re-import.
This is a display eligibility rule: it does not upgrade their evidence authority
or change the separate attestation requirements for run-group comparison.
Unmatched legacy rows, missing evidence, and explicitly invalid/absent evidence
remain excluded. Analysis projections stay attached to their source trial and
are not counted as separate benchmark task grades.

A read-only check on 2026-09-07 found 164 imported task attempts (158 succeeded,
6 failed) and 164 attached analyses. The revised predicate admits all 158
successful task imports, versus zero before the change, with no data rewrite.


The dedicated Runs views keep their all-status activity and diagnostics. Their reward cells explicitly say `not graded` for missing grades and `error`
for failed runs, including historical failures carrying a numeric reward. The
new filter defaults off, and no launch, retry, ingest, or stored result behavior
changes. Python integration tests exercise the shared predicate and counts;
web tests exercise individual rows, zero grades, links, and paging.


A read-only check of the ticket's Apex Agents task found three historical zero
scores: one `batch_attested` result with seven criterion grades and two
`invalid` results carrying `verifier_isolation_unproven`. The attested zero is
eligible; the invalid results remain available through Runs. Missing authority
and legacy rows without matching CLI task-run provenance remain excluded.

While the benchmark Tasks view is visible, membership grade counts and the open
graded-results page refresh every 30 seconds, including initially empty results.
This opt-in polling stops on unmount and does not poll taxonomy, corpus, or other
benchmark queries. The shared Runs hook retains its existing active-row polling
for callers that do not opt in.


## Legacy no-answer repair

A trial ingested before score-reason classification can retain a scored zero
and an attested verifier note saying no judge ran, while `_ge_score_reason` is
absent. The trial panel's legacy-note fallback recognizes that state; SQL
benchmark counts require the durable classification.

Use `ge-ingest attempt-outcome-backfill --include-score-reasons --job-id <id>
--dry-run` to inspect a specific job, then omit `--dry-run` to apply. This opt-in
repair uses the shared score-reason classifier and the bounded, scrubbed retained
artifact reader. It only labels unclassified host/batch-attested trials from a
complete readable collection of root and step verifier details. Step dimensions
use the same namespace and duplicate rejection as ingest. Descriptor-relative
reads refuse symlinks, unsafe files, collections over 4 MiB or 1,000 steps, and
steps with missing details. Missing, malformed, truncated, or
unattested evidence cannot establish no-answer status. Existing score reasons
are preserved. Original reward rows and trial history remain unchanged; the
completed-grade filter excludes the new `no_answer` label. The existing host END-observation/HMAC or Batch phase digest inspector must
revalidate the retained tree, and file identities are rechecked afterwards so
changed bytes cannot supply the classification. A conditional JSONB update
adds only the score-reason key and skips payloads changed during evidence reads.
That same update checks stored rewards: at least one scored zero, all dimensions
represented by the details (plus Harbor's root `reward` aggregate alias), no
nonzero/errored rewards, and no persisted criterion rows. Dry runs use the same
predicate. A grade changed during evidence reads therefore prevents repair.
A second pass makes no further changes. The command's existing agent-failure backfill still runs;
its dry-run report lists that separately from no-answer labels.

The verifier panel displays **not graded** as the headline for structured or
legacy-note no-answer evidence, retaining the verifier's raw dimension detail.
Legitimate zero grades continue to display 0.00; mixed judged/unjudged dimensions
and nonzero aggregates keep their headline score. Exception-bearing void trials
retain their dash even if stale structured or legacy no-answer evidence exists. The opt-in scan preserves the
existing agent-failure candidate set; use `--job-id`, `--limit`, and `--after`
to bound operator work. Known classifications and unattested trials skip file reads.


The seven initial manual labels were removed after review found that their
retained Batch phase trees no longer match the recorded digests. Their notes
still say the judge did not run, but the automated repair cannot establish
attested provenance until that historical evidence is reconciled. No reward
rows or other payload fields were changed by this rollback.


## Rubric score is the displayed score (principal decision, 2026-09-07)

The trial panel, trial API summaries, run lists, and benchmark result rows must
surface recorded partial credit when Harbor provides `mean_score`. A binary
primary reward can discard nearly all of the rubric information: the reported
APEX Accounting trial `0a297cd6-7939-4d9a-9a41-8d0940b043c3` passed 11 of 16
criteria, earning 12 of 17 weighted points (`mean_score = 0.7059`), but its
`tests/reward.toml` applies a 1.0 threshold and emitted `reward = 0.0`.
The headline should therefore display 0.71 as the rubric score. The raw Harbor
reward remains supporting detail. This supersedes a headline that prioritized
the binary result while relegating partial credit to the dimension breakdown.

`DISPLAY_REWARD_DIMENSIONS` in `reward_policy.py` owns the preference order.
The verifier panel consumes the selected dimension/value from the trial API;
it does not independently choose the largest score or recalculate the grade.
Run sorting uses the same preference for each trial before taking the maximum
for the job. A recorded mean_score of zero is selected, not treated as missing.
Benchmarks without that dimension retain their existing primary reward fallback.
No dimension is inferred or created for custom verifiers.

Display score, official primary reward, completed grading, execution attestation,
and task validity are separate facts. The primary reward remains unchanged in
Harbor payloads and reward rows, and Harbor metrics are not recomputed. The
completed-grade predicate still requires an explicit scored primary reward and
all existing completion, no-answer/error, inventory, CLI provenance, visibility,
and supersession checks. A raw zero is neither proof of an ungradeable task nor
proof that a judge did not run. In this threshold task the primary reward can
only be 0 or 1; Harbor itself accepts numeric rewards without a universal 0–1
restriction.

The retained reward file, trial result and DB rows agree on both numbers. A
local probe reproduced 0.7059 and 0 using Harbor's aggregation function and
confirmed 16 unique criteria with no criterion errors. This is presentation
policy, not a repair of the historical scores or an audit of the reference answer.


Upstream cross-check (2026-09-07): Mercor's APEX-Accounting paper, section 3.5,
uses Mean Criteria@3 as its primary leaderboard metric specifically to preserve
partial credit. Perfect-completion metrics are separate. This supports displaying
the recorded rubric score; a single weighted trial score is not itself the
multi-run leaderboard metric. No claim of exact upstream weighting equivalence
is made by this display change.
Source: https://arxiv.org/html/2607.27189v1#S3.SS5
