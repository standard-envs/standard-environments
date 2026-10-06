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
  at: "2026-10-06T13:23:42Z"
  method: "Readiness fault isolation (2026-10-06): read the changed readiness passage against admit and its production-shaped matrix. Four runtime/auth transport controls failed before the fix; 404 scoped worker, API lifecycle and migration checks now pass. Cancellation propagates, and warning tests verify credential redaction and 300-character details. No live cloud acceptance or whole-note verification is attested. Earlier: Borrowed-session, kind-only GCP lane and native-channel recovery paragraphs read against worker.service and API plugins.skill2env. Baseline failed 9 of 13 new controls; current scoped worker, API lifecycle and migration suite passed 379 tests. Ruff, scoped mypy and OKF validation passed. Fixtures use supported lanes, selected image policies and separate shared-CAS channels; no live cloud acceptance or whole-stack verification is attested."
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
  - "services/worker/tests/test_plugin_second_wave.py"
  - "services/worker/tests/test_durability.py"
  - "services/worker/tests/test_runner_policy_configuration.py"
  - "services/worker/tests/test_runner_selected_policy.py"
  - "services/worker/tests/test_runner_preparation_capacity_recovery.py"
  - "services/worker/tests/test_runner_preparation_phase_boundary.py"
  - "services/worker/tests/test_runner_preparation_vm_slot.py"
  - "services/worker/tests/test_worker_runner_preparation.py"
---

The worker dispatches registered prepare, checkpoint, completion and credential reconciliation handlers by job kind. Ordinary Harbor jobs retain their existing execution path. Missing creation handlers fail closed, and a second registered creation kind is covered without another worker feature branch.

A terminal status poll reconciles rotation again before checkpointing, because the poll can produce the final private rotation channel. Crossed job identities and unknown progress phases refuse to change durable generation state.

Before claiming a creation job, the worker probes its registered kind runner. An
unavailable or missing kind runner leaves that kind pending without consuming a
launch attempt; other ready kinds can still claim. Hosted Skill2Env remains
unavailable because its production runner has no trusted estate phase-admission
binding. This worker integration does not implement that shared admission or
establish hosted acceptance.

Readiness faults include runtime and authentication transport errors; cancellation
still propagates. Warnings retain exception types, redact credentials and limit
exception details to 300 characters.

A ready creation kind contributes its resolved environment to remote capacity
routing even when that environment has no generic runner. Its candidate filter
admits only that kind in that environment; ordinary Harbor jobs still require
their generic lane. Disabled lanes and the shared VM ceiling still prevent
claims.

Pending native-auth jobs remain in the saved-credential refresh sweep. Once a job
is running, its native runner owns rotation. Reconciliation retries channel
release even when publication already completed; transient publication failures
retain the channel. Plugin progress and credential writes use workflow ownership
checks, so a former workflow cannot commit over its replacement.

Cancellation and handle recovery lend their owned session to credential and
progress callbacks rather than requesting the same job lock from a second
connection. The borrowed session retains ownership checks on writes and is
re-locked after a callback commits. Plugin status polling commits before the
external status call, then re-locks before checkpointing. Rotation must be
durable before its native channel is released; cancellation tests check that
publication through an independent connection using fake credentials.

Creation result imports and terminal cleanup use a bounded persistence retry
budget while the admitted conversion retains its single paid launch attempt.
Failed plugin outcomes run the common failure-classification bookkeeping before
cleanup. Each kind's resource reconciler reads the environment declared by its
plugin and retains that kind's known jobs across deployments.
