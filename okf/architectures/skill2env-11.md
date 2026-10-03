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
  at: "2026-10-03T03:42:26Z"
  method: "Read against this component in the restacked local implementation; hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "web/src/app/(app)/tasks/[id]/workbench.tsx"
  - "web/src/components/skill2env-task-actions.tsx"
  - "web/src/components/skill2env-task-history.test.tsx"
  - "web/src/components/skill2env-task-history.tsx"
  - "web/src/data/client.ts"
  - "web/src/data/hooks.ts"
  - "web/src/data/skill2env-client.test.ts"
  - "web/src/data/skill2env-client.ts"
  - "web/src/lib/job-status.ts"
---

Owned generated task versions expose standalone execution, benchmark append, revalidation and sharing intent. Version history keeps earlier run evidence separate. The client preserves the immutable source identity for reuse and validates API responses.

The configuration client validates the server defaults and compressed upload limit instead of supplying its own values.
