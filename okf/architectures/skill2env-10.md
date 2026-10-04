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
  at: "2026-10-04T07:30:01Z"
  method: "Reviewed local admission, harness phase policies, artifact expansion and partial grades against code; 579 canonical Python tests and 24 UI tests passed. Normal mypy, TypeScript and lint passed. Earlier Docker/browser evidence is separate; hosted acceptance remains deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/harbor/harness_releases.py"
  - "packages/ge-core/tests/test_local_harbor_setup_egress.py"
  - "packages/ge-core/tests/test_harness_setup_feedback.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "services/api/tests/test_trial_directory_outputs.py"
  - "services/api/tests/test_trial_directory_work_feedback.py"
  - "services/api/tests/test_skill2env_runtime_lane_feedback.py"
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

An exact trusted runtime receipt admits a private generated source task only to the local Docker bounded builder. Direct and grouped GCP source builds still require a published, accepted task version. Base-image pins persist in the job configuration across recovery. Codex, Claude Code and Gemini CLI have separate setup and inference hosts; an explicitly offline verifier remains offline. Source builds refuse registered harnesses without reviewed setup metadata, including Antigravity CLI. Oracle and NOP do not need CLI downloads.

Claude's pinned Harbor installer uses native downloads on Debian and npm on Alpine. Its setup policy includes `downloads.claude.ai` and the legacy native-download host `storage.googleapis.com`, following the [Claude network requirements](https://code.claude.com/docs/en/network-config). Gemini uses nvm and npm for setup; its native Code Assist endpoint is declared in Google's [CLI server](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/code_assist/server.ts). These configuration regressions exercise phase separation and refusal before build-state creation; they do not prove a live Claude or Gemini installation or inference run.

The workbench shows reward-only dimensions alongside partially explained GE dimensions, suppresses duplicate names, and keeps the reported aggregate grade.

Debian APT follows a DNS service record to `debian.map.fastlydns.net`; Codex setup metadata includes that exact CDN hostname, while inference hosts do not. A real Docker regression fetches metadata for curl, Node.js, npm and ripgrep under the release setup allowlist. Debian documents the [CDN-backed service records](https://deb.debian.org/index.html). This local dependency setup requires no cloud resources.

Harbor can retain a declared output directory rather than individual files. The output catalog indexes retained files once by directory ancestors, then expands each declared directory once, including unmatched directories. Overlapping declarations preserve order and file deduplication. The existing bounded run-folder reader still enforces scrubbing and link refusal for local and stored trees. Deterministic list/read regressions bound expansion work for 5,000 retained files and 12,000 unmatched or repeated directory declarations.

Earlier browser evidence: a Codex trial reviewed the archived python-dotenv PR 662, retained its probe and review, and scored 1.0 on all five verifier dimensions without a trial exception; GE's validity gate remained unfinished. The current review pass uses PostgreSQL/CAS admission regressions, local artifact fixtures and UI tests, without a new browser trial or cloud resource changes.

Persisted Docker source-image pins participate in intent comparison, so an identical task submission replays the original job rather than conflicting after recovery.
