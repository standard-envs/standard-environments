---
type: architecture
title: "Skill2Env portfolio API"
description: "Skill2Env portfolio API delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "services/api/src/ge_api/main.py"
verified:
  by: "codex/skill2env"
  at: "2026-10-04T06:46:01Z"
  method: "Read the intake gate, ZIP schema, retained-source locks and artifact-root release against the changed code; 466 related API, CAS and migration tests passed. Hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "services/api/openapi.json"
  - "services/api/src/ge_api/main.py"
  - "services/api/src/ge_api/routers/owned_run_deletion.py"
  - "services/api/src/ge_api/routers/skill2env.py"
  - "services/api/src/ge_api/services/owned_run_deletion.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/trial_analysis.py"
  - "services/api/tests/test_owned_run_deletion_feedback.py"
  - "services/api/tests/test_skill2env_intake_feedback.py"
  - "services/api/tests/test_skill2env_portfolio.py"
---

Owner-scoped routes expose bounded intake, conversion, cancellation, revalidation, task history and sharing intent. Sharing records one exact version and explicit selected trials; it grants no publication authority. Selected terminal-run deletion uses an owner-bound preview and confirmation.

The local upload route streams at most 32 MiB into a private intake spool beneath the configured bundle root. The host-boundary registry reports that control-plane disk write separately from owner-confirmed execution-folder cleanup. No whole-object read is admitted by either entry.

All three source POST routes require enabled Skill2Env, the local environment, the Docker backend and local object storage before downloads or snapshot writes. ZIP refusal also precedes reading the upload stream or creating its spool. Read-only SkillHub search remains available while conversion is disabled. Hosted source intake is unavailable; this gate does not implement hosted owner quotas or establish cloud acceptance.

The OpenAPI upload operation declares its required raw binary ZIP body while the handler retains streamed size enforcement.

Deletion previews persist across API replicas and restart; atomic owner-scoped consumption accepts one confirmation. Task-history API tests retain earlier-version attribution, omit purged runs and refuse foreign owners and ordinary tasks.

Regrade and trial-analysis admission hold the retained source job before accepting dependent work. Confirmed deletion holds that job through cleanup and its outcome commit, and refuses sources feeding pending or running analyses. Waiting admissions recheck purged state before using evidence. Successful deletion clears only the selected trials' artifact CAS roots so the sweep can exclude them, while retaining task roots, adjacent runs and audit tombstones; a failed cleanup retains those trial roots.

Revalidation uses the shared admission service and preserves its credential-free exact bundle request. Configuration returns the server model, effort and upload limit. Import fixtures retain the complete Harbor audit report written by the validator.
