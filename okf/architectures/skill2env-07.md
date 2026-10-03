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
  at: "2026-10-03T03:42:26Z"
  method: "Read against this component in the restacked local implementation; hosted acceptance is deferred."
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
  - "services/api/tests/test_skill2env_portfolio.py"
---

Owner-scoped routes expose bounded intake, conversion, cancellation, revalidation, task history and sharing intent. Sharing records one exact version and explicit selected trials; it grants no publication authority. Selected terminal-run deletion uses an owner-bound preview and confirmation.

The local upload route streams at most 32 MiB into a private intake spool beneath the configured bundle root. The host-boundary registry reports that control-plane disk write separately from owner-confirmed execution-folder cleanup. No whole-object read is admitted by either entry.

Deletion previews persist across API replicas and restart; atomic owner-scoped consumption accepts one confirmation. Task-history API tests retain earlier-version attribution, omit purged runs and refuse foreign owners and ordinary tasks.

Revalidation uses the shared admission service and preserves its credential-free exact bundle request. Configuration returns the server model, effort and upload limit. Import fixtures retain the complete Harbor audit report written by the validator.
