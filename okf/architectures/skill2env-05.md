---
type: architecture
title: "Local conversion lifecycle"
description: "Local conversion lifecycle delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/factory.py"
verified:
  by: "codex/skill2env"
  at: "2026-10-04T06:00:37Z"
  method: "Read local cleanup retry and factory refusal against code and regressions; checked later worker integration read-only."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "packages/ge-core/src/ge_core/adapters/factory.py"
  - "packages/ge-core/src/ge_core/plugins/registry.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/local_runner.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/local_runtime.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/plugin.py"
  - "packages/ge-core/tests/plugins/skill2env/test_local_conversion.py"
  - "packages/ge-core/tests/plugins/skill2env/test_local_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_factory_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/test_creation_plugins.py"
  - "packages/ge-core/tests/test_config_factory.py"
---

Explicit Docker conversion requires a local development deployment, local storage, an immutable Codex image and the isolation policy. Its durable process journal supports worker adoption without duplicate creation. Creator and validator are separate processes; cancellation stops them and removes only their owned Docker resources before recording completion.

The host-boundary registry records local run-folder ownership, local CAS-root handoff and phase archive materialisation. These entries describe the explicit Docker execution host; they do not approve hosted provisioning.

Failed, cancelled and timed-out conversions capture a changed same-account login after the creator stops, remove its usable mount, and retain the private reconciliation channel until the worker releases it. Stopped-supervisor recovery follows the same order. A submit interrupted before its journal exists removes staged login files and can retry under the job lock. Fake-process tests exercise both phase orders, failure outcomes and rotation release without using Docker or real credentials.

After an inactive-process probe, status re-reads the journal before declaring failure so a just-written success survives. Secret discard refuses active or unknown processes and removes only the stopped job's private credential directory; adjacent jobs remain intact.

The registered package carries its README alongside the upstream license and
image definition, so distribution checks pass at the plugin's introduction.

This core layer adds no conversion-admission API. The worker layer in PR #686 passes persisted job kinds into runner selection, imports creation results through the platform lifecycle before Harbor ingestion, and reconciles native rotation before cleanup. The package README states that application integration belongs to the later platform layers; conversion remains disabled by default.

The configured Batch factory supplies no phase-admission callback. Mock coverage calls that factory with complete enabled settings and verifies that readiness and submit refuse before opening cloud channels or writing code, jobs or credentials. Hosted admission and acceptance remain unavailable.

A teardown failure persists the intended terminal outcome as `cleanup_status` while the handle remains running without a completion timestamp. The supervisor attempts owned-resource teardown even when login finalization fails; stopped-runtime status retries both steps without relaunching a phase. Completion becomes terminal only after teardown and usable-login removal succeed, preserving the original success, cancellation or failure. Mock regressions cover transient finalizer and Docker failures, recovery and active-process refusal.
