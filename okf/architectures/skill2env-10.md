---
type: architecture
title: "Local generated-task Harbor runs"
description: "Local generated-task Harbor runs delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/local_runner.py"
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
  - "packages/ge-core/src/ge_core/harbor/harness_releases.py"
  - "packages/ge-core/tests/test_local_harbor_setup_egress.py"
  - "services/api/tests/test_gcpbatch_gpu_admission.py"
  - "services/api/tests/test_skill2env_local_runs.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - "packages/ge-core/src/ge_core/harbor/harness_releases.py"
  - "packages/ge-core/tests/test_local_runner.py"
  - "services/api/src/ge_api/db/tables/jobs.py"
  - "services/api/src/ge_api/routers/run_groups.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/tests/test_run_groups_api.py"
  - "services/api/tests/test_sandbox_preflight.py"
  - "web/src/app/(app)/tasks/[id]/workbench-run-setup.test.tsx"
  - "web/src/modules/verifier-panel/module.test.tsx"
  - "web/src/modules/verifier-panel/module.tsx"
---

An exact trusted runtime receipt admits a private generated source task to the local bounded builder. Its base-image pins persist in the job configuration across recovery. Codex setup and inference hosts are separate release metadata; an explicitly offline verifier remains offline. The workbench displays reported reward dimensions without inventing an aggregate grade.

Debian APT follows a DNS service record to `debian.map.fastlydns.net`; Codex setup metadata includes that exact CDN hostname, while inference hosts do not. A real Docker regression fetches metadata for curl, Node.js, npm and ripgrep under the release setup allowlist. Debian documents the [CDN-backed service records](https://deb.debian.org/index.html). This local dependency setup requires no cloud resources.
