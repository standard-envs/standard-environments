---
type: architecture
title: "Registered creation jobs"
description: "Registered creation jobs delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "services/api/src/ge_api/plugins/__init__.py"
verified:
  by: "codex/skill2env-phase-admission"
  at: "2026-10-06T21:39:11Z"
  method: "Read the changed admission and image-preparation passages against the production factory, worker and phase adapter. A shared-reservation regression failed before the binding and passed afterward. The affected suite passes 1,261 tests; two Docker cases are deselected. Database-backed controls admit factory-built conversions, pin both phases, recover validation after restart and refuse cancellation or changed image policy. The added cancellation, completed-receipt, queued-state and unconfigured-policy controls pass; removing the early adapter callbacks makes both staging guards fail. Cloud channels are fakes; no hosted conversion or IAM acceptance is attested."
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
launch attempt; other ready kinds can still claim. The worker binds hosted Skill2Env to the same committed job reservation and
shared VM ceiling used by other VM jobs. A readiness probe has no claimed job
and cannot launch a phase. Each phase launch rechecks workflow ownership,
cancellation, the lane allowlist and owner activity. Both phases reuse one
reservation and one launch attempt. Hosted acceptance remains a separate real
conversion through the app.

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

Registered generation and validation images have separate selected-policy keys under `gcpbatch/skill2env/`. The control holder publishes those policies through the existing runner-preparation path. Queued jobs must match their current phase policy before admission. A phase transition checkpoints its handle before preparation; recovery prepares validation without rerunning generation. Launch checks the selected SQL proof immediately before Batch creation. Ordinary Harbor jobs keep their existing environment policy key.

Creation readiness is checked only for waiting, admission-eligible jobs on the registered backend in this deployment. A tool with no such job is skipped; its unavailable runner emits no idle warning. Active conversion status observation and the operator enablement switch are unchanged.

Inactive creation cancellation journals the request before status can advance to another phase; a completed validation receipt and successful provider state retain the finished result. Queued workflow reads use the durable phase policy key, so a matching prepared image remains in the capacity wait. Unconfigured creation images are omitted from policy publication.

The legacy worker controls now accept the session argument used by runner selection and include the production JSON configuration column in literal SQL rows. Their existing ingest, cleanup and host-lane assertions are unchanged; all 392 controls in the four affected worker suites pass on the fresh owned database.
