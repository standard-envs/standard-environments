---
type: architecture
title: "Generated-task portfolio controls"
description: "Generated-task portfolio controls delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "web/src/app/(app)/tasks/[id]/workbench.tsx"
verified:
  by: "claude/github-app-repo-sources"
  at: "2026-10-10T12:15:00Z"
  details: "Attestation only (repo sources, 2026-10-10): web/src/data/client.ts adds Repository to requestErrorDetail's subject union; nothing this note describes changed. Earlier: Attestation only (test timeouts, 2026-10-08): no note text changes; two Skill2Env component tests get longer per-test timeouts, with no assertion or behaviour change. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: no note text changes; dataset-client.ts changes the leaderboard configuration type and fetchRoundCompletion. Earlier: Studio settings (2026-10-07): scope check for the additive requested load-options response and unified settings form. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; client.ts and hooks.ts changed only in the endpoint model's sampling types and parser."
  method: "Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Test timeouts (2026-10-08): read the deletion-cap and sharing-selection sentences against the two tests; both still assert the 200-run cap and selection past offset 1,000. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: searched the note for leaderboard and round completion passages; it names none. The body was not otherwise re-read. Earlier: Studio settings (2026-10-07): searched this body for Studio, sampling, load_options, requested_load, ModelSettings and context length; read matching passages against the settings diff. Submission and harness notes updated below; other described request, roster and outcome contracts retain their shape. This is a scoped check, not a full re-verification. Earlier: Compaction switch (2026-10-07): searched this note for the mapped files this change touched (client.ts, hooks.ts, test_jobs_api.py) and for compaction and launch-request wording; it states nothing the change alters; the body was not re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for sampling and reasoning; it names neither. The body was not otherwise re-read. Earlier: Read the current portfolio, Workbench, history and client contracts after rebasing on merged #687; 76 scoped UI and 264 artifact/migration tests passed. All 11 second-wave regressions fail against the pre-fix component and pass unchanged after. Frozen web dependencies, TypeScript, touched ESLint, Ruff and mypy passed. Live browser checks used the prior retained conversion in an isolated database copy; no new trial or hosted acceptance is claimed."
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

## Validation on 2026-10-06

The browser opened the initially collapsed portfolio panel for a retained generated task, displayed the NVIDIA Research credit, selected its exact version for an owned benchmark, and received the successful append response. Sharing explicitly selected one completed trial, remained private pending review, and was withdrawn. A server-issued deletion preview named the selected run; choosing Keep runs preserved it. Opening the exact run displayed its retained transcript, all five Harbor reward dimensions, and three declared outputs.

The local database copy required its old fixture schema to be brought into the current model shape. This browser check does not validate a production migration or launch a new conversion or solver trial. Fresh disposable-VM acceptance remains pending.

Retained trial pages display the task name supplied by the trial API and a copyable trial ID, including generated-task trials. Missing task names use a neutral Trial heading; this presentation does not alter owner-only history or sharing controls.
