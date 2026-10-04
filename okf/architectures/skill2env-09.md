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
  at: "2026-10-04T07:08:07Z"
  method: "Changed readiness, retry, ownership, reconciliation and channel-release paragraphs read against worker.service and API plugins.skill2env; 759 related tests passed, including the production factory refusal. Hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/tests/test_skill2env_plugin_lifecycle.py"
  - "services/api/tests/test_skill2env_auth_release_feedback.py"
  - "services/api/src/ge_api/plugins/__init__.py"
  - "services/api/src/ge_api/plugins/registry.py"
  - "services/api/src/ge_api/plugins/skill2env.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/worker/src/ge_worker/settings.py"
  - "services/worker/tests/test_skill2env_worker.py"
  - "services/worker/tests/test_skill2env_worker_feedback.py"
---

The worker dispatches registered prepare, checkpoint, completion and credential reconciliation handlers by job kind. Ordinary Harbor jobs retain their existing execution path. Missing creation handlers fail closed, and a second registered creation kind is covered without another worker feature branch.

A terminal status poll reconciles rotation again before checkpointing, because the poll can produce the final private rotation channel. Crossed job identities and unknown progress phases refuse to change durable generation state.

Before claiming a creation job, the worker probes its registered kind runner. An
unavailable or missing kind runner leaves that kind pending without consuming a
launch attempt; other ready kinds can still claim. Hosted Skill2Env remains
unavailable because its production runner has no trusted estate phase-admission
binding. This worker integration does not implement that shared admission or
establish hosted acceptance.

Pending native-auth jobs remain in the saved-credential refresh sweep. Once a job
is running, its native runner owns rotation. Reconciliation retries channel
release even when publication already completed; transient publication failures
retain the channel. Plugin progress and credential writes use workflow ownership
checks, so a former workflow cannot commit over its replacement.

Creation result imports and terminal cleanup use a bounded persistence retry
budget while the admitted conversion retains its single paid launch attempt.
Failed plugin outcomes run the common failure-classification bookkeeping before
cleanup. Each kind's resource reconciler reads the environment declared by its
plugin and retains that kind's known jobs across deployments.
