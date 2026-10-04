---
type: architecture
title: "Generated-task portfolio controls"
description: "Generated-task portfolio controls delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "web/src/app/(app)/tasks/[id]/workbench.tsx"
verified:
  by: "codex/skill2env"
  at: "2026-10-04T18:17:49Z"
  method: "Read Workbench, history, sharing pagination and client status contracts against code; 335 UI tests passed across 11 files with one worker. The 11 new regressions failed against the original history component and passed unchanged after the fixes. An initial concurrent run timed out in the unchanged sharing-cap test; its isolated rerun passed. Full TypeScript and touched ESLint passed. Browser conversion/trial and hosted acceptance are separate gates."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "web/src/app/(app)/tasks/[id]/workbench.tsx"
  - "web/src/app/(app)/tasks/[id]/workbench-portfolio-feedback.test.tsx"
  - "web/src/components/skill2env-task-actions.tsx"
  - "web/src/components/skill2env-task-actions-feedback.test.tsx"
  - "web/src/components/skill2env-history-feedback.test.tsx"
  - "web/src/components/skill2env-history-second-wave.test.tsx"
  - "web/src/components/skill2env-task-history.test.tsx"
  - "web/src/components/skill2env-task-history.tsx"
  - "web/src/data/client.ts"
  - "web/src/data/hooks.ts"
  - "web/src/data/dataset-client.ts"
  - "web/src/data/dataset-sharing-pagination-feedback.test.ts"
  - "web/src/data/skill2env-client.test.ts"
  - "web/src/data/skill2env-client.ts"
  - "web/src/lib/job-status.ts"
---

Owned generated task versions expose standalone execution, benchmark append, revalidation and sharing intent. Version history keeps earlier run evidence separate. The client preserves the immutable source identity for reuse and validates API responses.

History loading and request failures remain visible; an ordinary task's intentional `null` response hides the panel. Owners can retry a failed history read. Revalidation displays the exact generation's status, stage, candidate outcomes and failure reason here through the existing owner-only status endpoint. Reads poll while the job is active and stop at a terminal outcome or request failure. Failed reads expose a retry button. Validation data stays scoped to its initiating owner and task version.

The history panel remounts when its task ID or owner changes, clearing selection, deletion previews and action messages. Late preview and validation responses cannot populate the new panel. Confirmed deletions still remove the original owner's cached results; after navigation they do not call the displayed view's deletion callback. Run history polls once per second while any listed run is nonterminal, including earlier-version and concurrent runs, and stops when all rows are terminal or the history read fails.

Deletion selection allows up to 200 runs per preview, matching the server limit. At that limit unchecked rows are disabled; selected rows remain available for deselection.

Sharing selection loads API trial pages only when requested. Completed rows remain selectable beyond the first 50 and beyond offset 1,000; loading another page preserves earlier selections and removes duplicate trial IDs. The UI caps selected IDs at the server's 1,000 limit. A failed page can be retried without hiding loaded rows. Default run-list callers retain their corpus merge and response shape.

Workbench terminal transitions refresh the retained verifier cache, including a retained trial ID first seen after the terminal status. Confirmed deletion removes the owner's cached deleted jobs and their known trial data, refreshes owner run lists, and immediately hides a displayed deleted run while navigation clears the exact-job route. Failed deletions, unrelated runs and another owner's caches remain available.

The current review validation uses rendered components, real query caches and mocked API responses. It proves progress, error/retry, pagination and deletion behavior in those tests; it does not provide a new browser conversion/trial or hosted acceptance result.

The configuration client validates the server defaults and compressed upload limit instead of supplying its own values.
