---
type: adr
title: "ADR-0067: Run facts and grade facts"
description: "An agent run's own facts (model, harness, reasoning level, usage, transcript) come from the run; its score and rubric come from the counted grading, which a grade map points at the run."
resource: "services/api/src/ge_api/services/trial_policy.py"
tags: [adr, regrade, grading, reasoning-effort, verifier]
status: stable
timestamp: "2026-12-19"
sources:
  - "services/api/src/ge_api/services/trial_policy.py"
  - "services/api/src/ge_api/services/results.py"
  - "services/api/src/ge_api/services/reasoning_effort_backfill.py"
  - "packages/ge-core/src/ge_core/harbor/verifier_details.py"
  - "services/api/src/ge_api/db/tables/score_projection.py"
related:
  - "okf/architectures/run-outcome-classification.md"
  - "okf/schemas/ctrf-test-results.md"
---

# ADR-0067: Run facts and grade facts

Agreed in the session of 2026-12-19 and planned in
[STA-1085](https://linear.app/standard-environments/issue/STA-1085), after an own-key Gradiated run (job `b9bc9d17`, pi on
`z-ai/glm-5.3-flash`) showed no model, no harness, `default effort` and no rubric once a Replace
regrade had graded it.

## Decision

1. **Run facts come from the run.** The model, harness, harness version, reasoning level, tokens,
   cost and transcript of an agent run are read from that run's own trial, never from whichever
   trial holds its grade.
2. **Grade facts come from the counted grading.** Reward, rubric criteria and judge are read from
   the grading marked counted for the run. `trial_grades(run_trial_id, grade_trial_id, counted)`
   and `trial_outcomes.root_trial_id` are the grade map; a Replace regrade adds a grading and
   moves `counted`, and leaves the run's facts where they are. A team grader's score for each seat is a
   grade fact, stored under the grading trial's id. Whether a seat did any work is a run fact, stored on its
   `trial_team_members` row ([ADR-0111](adr-0111-team-agent-analytics.md)).
3. **The level that ran is a run fact.** For a team, use the [run's seat levels](adr-0063-team-evaluations.md).
   A single agent that named no level records the level its CLI's
   log states (a regrade's source trial's log first), else the default its route froze at submission
   (`job_gateway_routes.model_default_reasoning_effort`, a regrade's source job's), for every
   API-key, own-key and catalog route; `default effort` shows only when neither states one.
4. **A grader's own report is its rubric.** Every report format a verifier writes is a row of
   `VERIFIER_DETAIL_FORMATS`; a CTRF test report (`ctrf.json`) is one, each test that ran a
   weight-0 criterion, since the task's own reward file is the score.

## Why

`authoritative_trial` dropped a replaced trial from every reader, run facts included, so each
regrade path had to copy the agent's identity onto the grader's trial, and a reader that missed
the copy showed nothing. Keeping the run as the one owner of its facts removes the copy for every
harness, lane, provider and grader.

## Rollout

Items 3 and 4 land first with their backfills (`backfill-reasoning-efforts`,
`verifier-details-backfill`). Item 1 moves every caller of `authoritative_trial` that reads run
facts onto the run's trial in one change, with the stored run-list, run-group, leaderboard-total
and round projections rebuilt through their version constants.
