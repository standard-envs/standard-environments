---
type: architecture
title: "Local conversion lifecycle"
description: "Local conversion lifecycle delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/factory.py"
verified:
  by: "claude/code-review-history"
  at: "2026-10-09T20:40:10Z"
  method: "Attestation only (code-review run-folder row, 2026-10-09): control_plane_allowlist.toml gains one [[outside]] row for .code-review/src/review_core/launcher/run.py, which names /tmp only to refuse it as the review's run folder; searched the body for code-review, code review, /tmp, temp folder and outside rows: no sentence names this file or row (skill2env-02's one 'code review' hit is an unrelated restack passage). Earlier: Email from the token (2026-10-08): Attestation only: test_config_factory.py's fake repository only takes the new keyword-only email argument to resolve(); searched the note for identity, resolve and config-factory passages and it names none. The body was not otherwise re-read. Earlier: Scoped acceptance update: read the added evidence passages against the retained repair integrity, source-builder journals, Harbor result and grader diagnostics. The repaired task builds and its four public tests pass in the world container; a real Codex trial completes with six mixed rewards and separate grading, without Oracle/NOP first. The original failed task and trial remain unchanged, both builders and job credential copies are cleaned, and the native login is unchanged. This verifies local execution of a manual task repair, not fresh automatic repair, full-score quality, browser completion or hosted acceptance."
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

Explicit Docker conversion requires a local development deployment, local storage and an immutable egress sidecar. Isolation policy version 1 is the default. The execution host builds the bundled authoring Dockerfile and locked CLI dependencies through GE's source builder unless an immutable Codex image override is configured. Only the helper recipe and npm manifests enter that build context; cleanup removes its owned build state and image after authoring. Local readiness reads the existing `GE_GCPBATCH__EGRESS_SIDECAR_IMAGE` setting; both phases freeze its digest and include it in a trusted copy of Harbor's sidecar context inside the dedicated phase process. They stage pin-specific names for GE's creator network and the daemon's native platform before network use; different pins do not overwrite each other's aliases. The original process context is restored after the phase. Its durable process journal supports worker adoption without duplicate creation. Creator and validator are separate processes; cancellation stops them and removes only their owned Docker resources before recording completion.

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

Local staging selects `linux/amd64` for the trusted egress helper, matching GE's
source-builder helper contract, even when the Docker daemon is ARM64. Task and
authoring image platform selection remain their normal Docker build behavior.
The before-fix local conversion stopped at sidecar pull with no matching ARM64
manifest; its credential copy was cleaned and the user's login file was unchanged.

The retry completed fresh planner/creator execution and packaging with the
default built image. The original login file was unchanged and owned credential
copies were removed. The retained Sentry-style task is a generated fixture; its
later explicitly requested trial failed an authored Dockerfile assertion before
a solver ran. The README records both the successful creation and failed trial.

A separately retained manual repair of the fresh generated task completed normal
local Harbor trial `ed20bcb1-ad2e-4195-aec2-d21848df0625`. Both task recipes built,
Codex submitted its review and the separate grader produced six mixed rewards;
coverage scored zero, so this is execution evidence without a full-score claim.
The original failed task is intact. Owned builders and login copies were cleaned,
and the native login was unchanged. The README records exact digests and scores.

## Supplied project input (2026-10-07)

Local generation uses the same project acquisition, prompt inputs and per-attempt copies as GCP. A requested project failure stops before planning. The original source and Git objects survive regular-file CAS transport; Git link blobs are restored only inside the world image. Local creation still grants no runtime score.
