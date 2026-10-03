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
  at: "2026-10-03T03:42:26Z"
  method: "Read against this component in the restacked local implementation; hosted acceptance is deferred."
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
  - "packages/ge-core/tests/test_build_batch_runner_image_script.py"
  - "scripts/build_batch_runner_image.py"
---

The common runtime bounds candidate handoff, runs Harbor validation without the creator login and refuses unenforced native credential protections. The optional Batch adapter retains separate phase receipts and cleanup. Hosted acceptance is deferred; no Terraform resources ship with this feature.

The real Docker fake-login test runs bash with the generator launch policy and checks direct, symlink and procfs reads. The common phase executor materialises admitted source and task archives beneath owned execution state; the host-boundary registry records that disk use.

The optional Batch phase removes its usable login before publishing rotated bytes. Nested cleanup closes the network and both storage clients even when another cleanup step fails; malformed request identity also closes those clients. Local fake-port tests cover creator and rotation failures, credential refusal, cleanup failure, and credential-free validation receipts without contacting GCP.

The secured Harbor adapter refuses missing or multiple trial results, trial exceptions, and absent verifier rewards. Hermetic coverage checks those refusals and the single-trial execution bounds.
