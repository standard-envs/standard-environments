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
  - "services/api/tests/test_task_qa_experiment_discovery.py"
  - "services/api/tests/test_task_qa_prompt_experiments.py"
---

Configure comparison freezes exact draft revisions, skill overlays and task IDs.
For My Tasks and ordinary collections, the task set and detached discovery come from
the proposing turn's saved scope, so later evidence changes cannot alter the comparison
or discover unrelated tasks.
Repository arm construction lives in a helper; the caller keeps its commit, final
authorization/source/draft checks and result storage together.
Comparison preparation reuses detached verified bases, then revalidates conversation,
proposal and repository identity before saving its frozen arms. Repository preparation
also locks the referenced task drafts and checks their current revisions after overlay
streaming. A changed draft returns 409 without caching an experiment; preparation can
then retry against the current draft. Collection preparation retains task identity
locks through experiment storage; draft writers take those same locks, so no
intermediate commit requires a second revision check.
Each task's draft checks and differences use a separate manifest/configuration
working set and release full inputs before the next task. There is no aggregate
input/output or task-count threshold; existing per-object validation remains.
Authoring uses its existing bundle digest reader and collection prompt reads use
the canonical prompt reader shared with tools and approval.
Draft changes must be limited to the exact
instructions declared by the committed task configuration.
Edited skill diffs retain CAS references captured before overlay streaming releases
workspace locks, so later edits cannot change the displayed frozen comparison.
Retries return the retained experiment without fetching GitHub. Competing builds
return the first committed experiment, including its approved launch request, after
the pending preparation completes its final authorization and source checks.
The review shows all prompt differences in those arms, including existing workspace
edits. Code/grading edits and unlisted skill changes refuse preparation. The existing
launcher accepts one target version for QA and submits committed and edited arms
with the same model, effort, judge,
repetitions and lane; the API verifies that equality and the frozen references.
At least one selected task must be affected by the proposal. The proposal retains
the comparison and run-group links. An approved edit is not evidence of improvement;
inspect the completed evaluations before using the existing manual PR flow.
