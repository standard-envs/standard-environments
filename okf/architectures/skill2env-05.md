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
  at: "2026-10-05T18:00:36Z"
  method: "Local configuration fixture (2026-10-05): read the pinned-sidecar requirement against Skill2EnvSettings.missing and the existing lifecycle paragraph. The old incomplete fixture failed while two package/routing controls passed; all three pass with an explicit pinned sidecar and a missing-sidecar refusal assertion. Production behavior is unchanged. No new Docker or cloud execution is attested. Earlier: Read local launch retirement, cancellation fencing, rotation retry and pinned sidecar staging against code. Exact-HEAD production overlay failed 13 new test cases and passed two controls; restored fixes passed 427 targeted tests, with two Docker tests deselected. Three changed production files passed mypy; no Docker or cloud execution was performed."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/config.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/README.md"
  - "packages/ge-core/tests/plugins/skill2env/test_local_second_wave.py"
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

Explicit Docker conversion requires a local development deployment, local storage, immutable Codex and egress sidecar image references, and the isolation policy. Local readiness reads the existing `GE_GCPBATCH__EGRESS_SIDECAR_IMAGE` setting; both phases freeze and stage its digest under Harbor's content-addressed name before network use. Its durable process journal supports worker adoption without duplicate creation. Creator and validator are separate processes; cancellation stops them and removes only their owned Docker resources before recording completion.

The host-boundary registry records local run-folder ownership, local CAS-root handoff and phase archive materialisation. These entries describe the explicit Docker execution host; they do not approve hosted provisioning.

Failed, cancelled and timed-out conversions capture a changed same-account login after the creator stops, remove its usable mount, and retain the private reconciliation channel until the worker releases it. Stopped-supervisor recovery follows the same order. A submit interrupted before supervisor spawning retires its handle and launch intent and removes staged login files under the job lock, so the same job can retry. Revalidation never stages a resolved creator login. Generation checks the encoded login against the existing one-MiB cap before parsing or either private write. Fake-process tests exercise both phase orders, failure outcomes and rotation release without using Docker or real credentials.

After an inactive-process probe, status re-reads the journal before declaring failure so a just-written success survives. Secret discard refuses active or unknown processes and removes only the stopped job's private credential directory; adjacent jobs remain intact.

The registered package carries its README alongside the upstream license and
image definition, so distribution checks pass at the plugin's introduction.

This core layer adds no conversion-admission API. The worker layer in PR #686 passes persisted job kinds into runner selection, imports creation results through the platform lifecycle before Harbor ingestion, and reconciles native rotation before cleanup. The package README states that application integration belongs to the later platform layers; conversion remains disabled by default.

The configured Batch factory supplies no phase-admission callback. Mock coverage calls that factory with complete enabled settings and verifies that readiness and submit refuse before opening cloud channels or writing code, jobs or credentials. Hosted admission and acceptance remain unavailable.

A teardown failure persists the intended terminal outcome as `cleanup_status` while the handle remains running without a completion timestamp. The supervisor attempts owned-resource teardown even when login finalization fails; stopped-runtime status retries both steps without relaunching a phase. A validated rotation is durably copied to `rotation-pending.json` before removing `auth.json`, then published to `rotated.json`. If even the pending-copy write fails, cleanup retains the mounted filename as the sole validated recovery copy while removing owned Docker resources; status retries finalization before a terminal receipt. Cancellation and terminal publication share the admission lock, and accepted cancellation replaces a pending success outcome. A stale cancellation status read is rechecked under that lock before its marker can be accepted. Mock regressions cover transient finalizer and Docker failures, recovery and active-process refusal.

The sandbox probe inherits the creator job label and mounts only `NOT_A_CREDENTIAL` canary bytes. A mocked command inspection verifies both facts; native login is never used by the probe.

The package configuration test supplies an immutable sidecar reference to `Skill2EnvSettings.missing`, matching the deployment setting used by local readiness. It also asserts that omitting the sidecar reports `egress_sidecar_image`; local execution still requires no cloud identity.
