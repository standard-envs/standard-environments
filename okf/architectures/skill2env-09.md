---
type: architecture
title: "Registered creation jobs"
description: "Registered creation jobs delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "services/api/src/ge_api/plugins/__init__.py"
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
  - "services/api/tests/test_skill2env_plugin_lifecycle.py"
  - "services/api/src/ge_api/plugins/__init__.py"
  - "services/api/src/ge_api/plugins/registry.py"
  - "services/api/src/ge_api/plugins/skill2env.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/worker/src/ge_worker/settings.py"
  - "services/worker/tests/test_skill2env_worker.py"
---

The worker dispatches registered prepare, checkpoint, completion and credential reconciliation handlers by job kind. Ordinary Harbor jobs retain their existing execution path. Missing creation handlers fail closed, and a second registered creation kind is covered without another worker feature branch.

A terminal status poll reconciles rotation again before checkpointing, because the poll can produce the final private rotation channel. Crossed job identities and unknown progress phases refuse to change durable generation state.
