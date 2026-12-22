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
trial may arrive through both. Some older grades have no task lock or no matching retained task version.

## Decision

Read local jobs on CLI push, including uncommitted files. GitHub imports
read only the chosen commit. For a mapped team package, use the launcher
root even when the caller names its inner task. Use the task root for an
ordinary task. Read its jobs separately. Store evidence in shared CAS
and project private external submissions through Harbor ingestion. Scope
source IDs to the owner and family. Preserve the execution and grader digests
independently of the commit that supplied the files. Attach a regrade to
the source execution and omit copied agent usage from its grade.

## Graded attempts (2026-12-22)

The owner sees imported grades and hosted grades in one count and table.
An import is an ordinary private submission. Source metadata remains
available through the owner API. The regular run list includes ungraded
attempts. Public ranking and comparison eligibility remain separate.

## Consequences

A history-only change keeps the task version. For an existing owner, family and
source trial ID, a different trial subtree digest is a conflict. Keep the
first record regardless of which transport supplied it. A regrade that
disagrees with its source execution digest also conflicts. Only the owner can see raw evidence. A historical snapshot can
show its awarded points without a verified execution version. Controls and
unresolved versions stay out of comparisons. Unit dimensions contribute one
point each. A weighted rubric contributes the sum of earned criterion points.
An explicit verifier total counts once. Client-supplied grades never enter
public rankings. The importer counts a trial as incomplete if a metadata
file exceeds Harbor’s existing verifier details read limit. The raw files
remain in private storage. Both import paths read the locks first to identify
regrades. The importer queues only their job and trial names, then reads and
saves one regrade at a time after processing the originals.
