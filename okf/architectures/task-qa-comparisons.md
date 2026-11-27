---
type: architecture
title: "Task QA comparison preparation"
description: "Frozen prompt arms, source fences, input lifetime and retained retries."
status: draft
tags: [architecture, task-qa, comparisons]
sources:
  - "okf/architectures/task-qa.md"
  - "okf/architectures/prompt-workspaces.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/task_qa_comparisons.py"
  - "services/api/tests/test_task_qa_collection_comparison_lock.py"
  - "services/api/tests/test_task_qa_comparison_budget.py"
  - "services/api/tests/test_task_qa_prompt_experiments.py"
---

Configure comparison is for My Tasks and ordinary collections only and freezes exact
draft revisions and task IDs. Approved repository edits land in Prompts, whose run
launcher already runs committed and edited arms, so `prepare_experiment` refuses a
repository proposal with 409 "Test approved repository prompt edits from the Prompts
tab"; an experiment a repository proposal already saved is still returned.
The task set and detached discovery come from the proposing turn's saved scope, so
later evidence changes cannot alter the comparison or discover unrelated tasks.
Comparison preparation reuses detached verified bases. Collection preparation retains
task identity locks through experiment storage; draft writers take those same locks,
so no intermediate commit requires a second revision check.
Each task's draft checks and differences use a separate manifest/configuration
working set and release full inputs before the next task. There is no aggregate
input/output or task-count threshold; existing per-object validation remains.
Authoring uses its existing bundle digest reader and collection prompt reads use
the canonical prompt reader shared with tools and approval.
Draft changes must be limited to the exact
instructions declared by the committed task configuration.
Retries return the retained experiment. Competing builds
return the first committed experiment, including its approved launch request, after
the pending preparation completes its final authorization and source checks.
The review shows all prompt differences in those arms, including existing draft
edits. Code/grading edits refuse preparation. The existing
launcher accepts one target version for QA and submits committed and edited arms
with the same model, effort, judge,
repetitions and lane; the API verifies that equality and the frozen references.
The effort that equality compares is the request: two arms that both left it to the CLI match, and the
pickers that name them print `default effort` for it (2026-11-09), not the level a run's log states.
At least one selected task must be affected by the proposal. The proposal retains
the comparison and run-group links. An approved edit is not evidence of improvement;
inspect the completed evaluations before using the existing manual PR flow. The proposal
card shows a settled comparison's [measured verdict](../strategy/ge-analyze-implementation.md).
A refinement's evaluation names the refinement's issue as its origin. `experiment_origin`
reads that from the proposal rather than the request, so `validate_experiment` leaves
`origin` out of the approved-request match; a plain prompt experiment names no origin.
A rerun's match also takes each arm's `credential_id` and `judge_credential_id` from the
approved arms, since Run again swaps a key that no longer runs for the launcher's pick
(`RERUN_KEYS`, PR 2846). The stored approved request keeps the approved keys, because
`POST /run-groups/comparisons` matches a resent first launch against it (`rerun=False`)
before its idempotent replay; each rerun group's `launch_request` holds the keys it ran on.
