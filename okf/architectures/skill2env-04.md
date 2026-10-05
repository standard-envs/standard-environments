---
type: architecture
title: "Conversion phase isolation"
description: "Conversion phase isolation delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
verified:
  by: "codex/skill2env"
  at: "2026-10-05T18:28:45Z"
  method: "PR 680 handoff follow-up: read the archive-bound paragraph against runtime export and extraction. Two 80 MiB candidates failed before the aggregate-limit fix; their inventory and exact file hashes now survive archive roundtrip. Existing compressed, expanded and entry refusal assertions retain separate limits. No VM or live Harbor acceptance is claimed. Earlier: Shared wheel CAS (2026-10-05): read only the new storage-channel paragraph against Skill2EnvGcpRunner._launch and the ordinary Batch _code_env path. The unchanged two-phase regression failed on the batch store URL before the fix; 89 local phase checks pass after the fix and updating a streamed stat fixture with main's link-count field. These checks do not verify live IAM or hosted execution. Earlier: Read journal recovery, scoped secret rights, registry readiness and provider bounds against code; 432 targeted fake-channel regressions passed without cloud access."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/tests/test_gcp_batch_runner.py"
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "images/batch-runner/Dockerfile"
  - "infra/gcpbatch/skill2env-runtime.md"
  - "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - "packages/ge-core/src/ge_core/config.py"
  - "packages/ge-core/src/ge_core/deployment_switches.py"
  - "packages/ge-core/src/ge_core/gcp_batch/client.py"
  - "packages/ge-core/src/ge_core/gcp_batch/testing.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/gcp_runner.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/runtime.py"
  - "packages/ge-core/tests/plugins/skill2env/test_generator_security.py"
  - "packages/ge-core/tests/plugins/skill2env/test_runtime.py"
  - "packages/ge-core/tests/plugins/skill2env/test_phase_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_gcp_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_phase_second_wave.py"
  - "packages/ge-core/tests/test_build_batch_runner_image_script.py"
  - "scripts/build_batch_runner_image.py"
---

The common runtime bounds candidate handoff, runs Harbor validation without the creator login and refuses unenforced native credential protections. The optional Batch adapter retains separate phase receipts and cleanup. Hosted acceptance is deferred; no Terraform resources ship with this feature.

The real Docker fake-login test runs bash with the generator launch policy and checks direct, symlink and procfs reads. The common phase executor materialises admitted source and task archives beneath owned execution state; the host-boundary registry records that disk use.

The optional Batch phase removes its usable login before publishing rotated bytes. Nested cleanup closes the network and both storage clients even when another cleanup step fails; malformed request identity also closes those clients. Local fake-port tests cover creator and rotation failures, credential refusal, cleanup failure, and credential-free validation receipts without contacting GCP.

The secured Harbor adapter refuses missing or multiple trial results, trial exceptions, and absent verifier rewards. Hermetic coverage checks those refusals and the single-trial execution bounds.

Archive transfer uses a bounded object prefix and a separate compressed ceiling for tar and gzip overhead. Creator hosts pass the canonical network-policy parser before proxy startup; the phase host logs Docker into the trusted registry before private pulls.

The Batch adapter normalises network paths, resolves sidecar digests and cancels inactive live jobs before applying terminal retention. Validation waits for durable owner-login reconciliation and deletion. Every launch requires a trusted admission callback; an unbound runner refuses configured hosted execution before code, secret or job writes.

Initial credential creation is preceded by a durable secret intent. Retrying interrupted creation reuses the exact provider payload, and recovery cannot launch generation without a saved version. A separate completion object preserves login deletion across stale journal writes from different workers.

Artifact Registry sidecars require the matching Docker login host during readiness. Initial and rotated hosted credentials are bounded at 64 KiB; rotation refusal still removes the local login and closes network and storage channels. Local credential limits remain unchanged.

Skill2Env requests version-add rights only for its generation identity on the job-owned secret. Existing secret clients retain accessor-only defaults. Reconciliation reports malformed managed secret IDs as foreign resources and preserves them for operator review.

Mock regressions cover these boundaries without cloud resources or credentials. Shared estate admission and hosted acceptance remain unimplemented; local phase tests cannot establish either.

Both phase launches ship worker wheels through `GcpBatchClients.tree_cas` and set `CODE_STORE_ENV` to `gs://{settings.storage.bucket}`, matching the ordinary Batch runner. Task trees use the same shared CAS bucket. Control records remain in the Batch bucket under `skill2env/control/<job>/`. The two-phase regression uses distinct CAS stores and checks actual wheel bytes in the shared store and their absence from the Batch store.

Archive export and extraction allow the validator’s aggregate handoff: eight task trees bounded independently at 10,000 entries and 128 MiB, their containing directories, and a 64 KiB inventory. The compressed ceiling derives from that aggregate byte and entry budget. Per-task validation still applies after extraction.
