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
  - "services/api/openapi.json"
  - "services/api/src/ge_api/main.py"
  - "services/api/src/ge_api/routers/owned_run_deletion.py"
  - "services/api/src/ge_api/routers/skill2env.py"
  - "services/api/src/ge_api/services/owned_run_deletion.py"
  - "services/api/tests/test_skill2env_portfolio.py"
---

Owner-scoped routes expose bounded intake, conversion, cancellation, revalidation, task history and sharing intent. Sharing records one exact version and explicit selected trials; it grants no publication authority. Selected terminal-run deletion uses an owner-bound preview and confirmation.
