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
  at: "2026-10-04T05:41:55Z"
  method: "Read phase isolation fixes against code and mock regressions; hosted admission and acceptance remain unavailable."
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
  - "packages/ge-core/src/ge_core/plugins/skill2env/gcp_runner.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/runtime.py"
  - "packages/ge-core/tests/plugins/skill2env/test_generator_security.py"
  - "packages/ge-core/tests/plugins/skill2env/test_runtime.py"
  - "packages/ge-core/tests/plugins/skill2env/test_phase_runtime_feedback.py"
  - "packages/ge-core/tests/plugins/skill2env/test_gcp_runtime_feedback.py"
  - "packages/ge-core/tests/test_build_batch_runner_image_script.py"
  - "scripts/build_batch_runner_image.py"
---

The common runtime bounds candidate handoff, runs Harbor validation without the creator login and refuses unenforced native credential protections. The optional Batch adapter retains separate phase receipts and cleanup. Hosted acceptance is deferred; no Terraform resources ship with this feature.

The real Docker fake-login test runs bash with the generator launch policy and checks direct, symlink and procfs reads. The common phase executor materialises admitted source and task archives beneath owned execution state; the host-boundary registry records that disk use.

The optional Batch phase removes its usable login before publishing rotated bytes. Nested cleanup closes the network and both storage clients even when another cleanup step fails; malformed request identity also closes those clients. Local fake-port tests cover creator and rotation failures, credential refusal, cleanup failure, and credential-free validation receipts without contacting GCP.

The secured Harbor adapter refuses missing or multiple trial results, trial exceptions, and absent verifier rewards. Hermetic coverage checks those refusals and the single-trial execution bounds.

Archive transfer uses a bounded object prefix and a separate compressed ceiling for tar and gzip overhead. Creator hosts pass the canonical network-policy parser before proxy startup; the phase host logs Docker into the trusted registry before private pulls.

The Batch adapter normalises network paths, resolves sidecar digests and cancels inactive live jobs before applying terminal retention. Validation waits for durable owner-login reconciliation and deletion. Every launch requires a trusted admission callback; an unbound runner refuses configured hosted execution before code, secret or job writes.

Mock regressions cover these boundaries without cloud resources or credentials. Shared estate admission and hosted acceptance remain unimplemented; local phase tests cannot establish either.
