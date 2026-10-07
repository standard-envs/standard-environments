---
type: architecture
title: "Local conversion lifecycle"
description: "Local conversion lifecycle delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/factory.py"
verified:
  by: "codex/skill2env-ordinary-runner"
  at: "2026-10-07T00:54:08Z"
  method: "Scoped private-creation correction: read only the changed creation, receipt and execution passages against engine.py, both phase runtimes, TaskPostChecker, the importer and sandbox admission. The affected Skill2Env core/API/worker suite passes 1,445 checks with two deselected; seven-source-file mypy and Ruff pass. A local existing-task packaging check preserves the python-dotenv task recipes and its 42-file project archive, without trial rewards. Fresh authoring and hosted creation remain pending. Earlier evidence: Read the changed admission and image-preparation passages against the production factory, worker and phase adapter. A shared-reservation regression failed before the binding and passed afterward. The affected suite passes 1,254 tests; two Docker cases are deselected. Database-backed controls admit factory-built conversions, pin both phases, recover validation after restart and refuse cancellation or changed image policy. Cloud channels are fakes; no hosted conversion or IAM acceptance is attested."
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
  - "packages/ge-core/tests/plugins/skill2env/test_local_682_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_local_second_wave.py"
  - "packages/ge-core/tests/plugins/skill2env/test_settings_681_accounts.py"
  - "packages/ge-core/tests/plugins/skill2env/test_settings_681_capacity.py"
  - "packages/ge-core/tests/plugins/skill2env/test_settings_681_preflight.py"
  - "packages/ge-core/tests/plugins/skill2env/test_settings_iam_681_remaining.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/README.md"
  - "packages/ge-core/tests/plugins/skill2env/test_local_conversion.py"
  - "packages/ge-core/tests/plugins/skill2env/test_local_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_factory_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/test_creation_plugins.py"
  - "packages/ge-core/tests/test_config_factory.py"
---

Explicit Docker conversion requires a local development deployment, local storage, immutable Codex and egress sidecar image references, and the isolation policy. Local readiness reads the existing `GE_GCPBATCH__EGRESS_SIDECAR_IMAGE` setting; both phases freeze its digest and include it in a trusted copy of Harbor's sidecar context inside the dedicated phase process. They stage pin-specific names for GE's creator network and the daemon's native platform before network use; different pins do not overwrite each other's aliases. The original process context is restored after the phase. Its durable process journal supports worker adoption without duplicate creation. Creator and validator are separate processes; cancellation stops them and removes only their owned Docker resources before recording completion.

The local packaging phase saves new private creations without launching Oracle/NOP. It requests those trials only for explicit revalidation; creation receipts cannot set a runtime-validation timestamp. The task still defines its own agent/world and separate grader Dockerfiles for later ordinary execution.

The host-boundary registry records local run-folder ownership, local CAS-root handoff and phase archive materialisation. These entries describe the explicit Docker execution host; they do not approve hosted provisioning.

Failed, cancelled and timed-out conversions capture a changed same-account login after the creator stops, remove its usable mount, and retain the private reconciliation channel until the worker releases it. Stopped-supervisor recovery follows the same order. A submit interrupted before supervisor spawning retires its handle and launch intent and removes staged login files under the job lock, so the same job can retry. Revalidation never stages a resolved creator login. Generation checks the encoded login against the existing one-MiB cap before parsing or either private write. Fake-process tests exercise both phase orders, failure outcomes and rotation release without using Docker or real credentials.

Credential finalization holds the existing job lock from source selection through rotation publication and mounted-login removal. The lock is released before awaiting Docker teardown. Reaper thread startup occurs after the successful-spawn boundary. If thread allocation fails, submission returns the running handle and retains an asynchronous fallback task until the child exits and is reaped. It needs no further status polling and survives runner replacement, including when a terminal receipt already exists.

Local admission and phase execution validate both creator and build host lists with the shared exact-host parser. Invalid lists fail before credential staging at admission and before source or Docker IO in the phase. Empty lists retain deny-all semantics. The mocked revalidation fixture supplies the native Docker platform alongside its mocked command boundary. Four inherited Docker readiness fixtures now supply the required pinned sidecar and use exact hosts consumed by local execution; optional cloud identity and machine-limit assertions remain.

After an inactive-process probe, status re-reads the journal before declaring failure so a just-written success survives. Secret discard refuses active or unknown processes and removes only the stopped job's private credential directory; adjacent jobs remain intact.

The registered package carries its README alongside the upstream license and
image definition, so distribution checks pass at the plugin's introduction.

This core layer adds no conversion-admission API. The worker layer in PR #686 passes persisted job kinds into runner selection, imports creation results through the platform lifecycle before Harbor ingestion, and reconciles native rotation before cleanup. The package README states that application integration belongs to the later platform layers; conversion remains disabled by default.

The configured Batch factory returns an unbound adapter. Direct readiness and submit calls still refuse before opening cloud channels or writing code, jobs or credentials. The worker binds readiness separately from launch authority; each launch checks its claimed job and selected phase image. Docker conversion retains its existing local path. Hosted acceptance remains to be run through the app.

A teardown failure persists the intended terminal outcome as `cleanup_status` while the handle remains running without a completion timestamp. The supervisor attempts owned-resource teardown even when login finalization fails; stopped-runtime status retries both steps without relaunching a phase. A validated rotation is durably copied to `rotation-pending.json` before removing `auth.json`, then published to `rotated.json`. If even the pending-copy write fails, cleanup retains the mounted filename as the sole validated recovery copy while removing owned Docker resources; status retries finalization before a terminal receipt. Cancellation and terminal publication share the admission lock, and accepted cancellation replaces a pending success outcome. A stale cancellation status read is rechecked under that lock before its marker can be accepted. Mock regressions cover transient finalizer and Docker failures, recovery and active-process refusal.

The sandbox probe inherits the creator job label and mounts only `NOT_A_CREDENTIAL` canary bytes. A mocked command inspection verifies both facts; native login is never used by the probe.

The package configuration test supplies an immutable sidecar reference to `Skill2EnvSettings.missing`, matching the deployment setting used by local readiness. It also asserts that omitting the sidecar reports `egress_sidecar_image`; local execution still requires no cloud identity.
