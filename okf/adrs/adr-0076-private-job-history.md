---
type: adr
title: "ADR-0076: Keep imported job history separate from task versions"
description: "Attach private Harbor output to the owner's task family through ordinary submissions."
resource: "services/api/src/ge_api/services/task_history.py"
tags: [adr, harbor, evaluations, storage]
status: stable
timestamp: "2026-12-21"
sources:
  - "services/api/src/ge_api/services/task_history.py"
  - "services/api/src/ge_api/services/history_score.py"
  - "packages/ge-cli-core/src/ge_cli_core/job_history.py"
  - "services/api/src/ge_api/services/upload_sessions.py"
  - "services/api/src/ge_api/services/repo_imports.py"
related:
  - "okf/architectures/run-submission.md"
  - "okf/architectures/repo-imports.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1070"
---

# ADR-0076: Keep imported job history separate from task versions

[STA-1070](https://linear.app/standard-environments/issue/STA-1070) requires
CLI push and repository imports to preserve completed attempts. The same
trial may arrive through both. A historical grade can outlive its task lock.

## Decision

Read the selected folder's jobs separately. Store evidence in shared CAS
and project private external submissions through Harbor ingestion. Scope
source IDs to the owner and family. Preserve the execution and grader digests
independently of the commit that supplied the files. Attach a regrade to
the source execution and omit copied agent usage from its grade.

## Consequences

A history-only change keeps the task version. A conflicting trial stays
unchanged. Only the owner can see raw evidence. A historical snapshot can
show its awarded points without a verified execution version. Controls and
unresolved versions stay out of comparisons. Unit dimensions contribute one
point each. A weighted rubric contributes the sum of earned criterion points.
An explicit verifier total counts once.
