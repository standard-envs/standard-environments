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
  at: "2026-10-03T17:43:09Z"
  method: "Read against the restacked local runner, release metadata and output reader; real Docker setup, browser solver and 139 artifact tests passed. Hosted acceptance is deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/harbor/harness_releases.py"
  - "packages/ge-core/tests/test_local_harbor_setup_egress.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "services/api/tests/test_trial_directory_outputs.py"
  - "services/api/tests/test_gcpbatch_gpu_admission.py"
  - "services/api/tests/test_skill2env_local_runs.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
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

Harbor can retain a declared output directory rather than individual files. The output catalog lists its descendants through the existing bounded run-folder reader, keeps the directory prefix boundary, deduplicates overlapping declarations, and preserves scrubbing and link refusal for local and stored trees. A browser-launched Codex trial reviewed the archived python-dotenv PR 662, retained its probe and review, and scored 1.0 on all five verifier dimensions without a trial exception; GE's validity gate remains unfinished.

Persisted Docker source-image pins participate in intent comparison, so an identical task submission replays the original job rather than conflicting after recovery.
