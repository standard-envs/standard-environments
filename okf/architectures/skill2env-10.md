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
  method: "Scoped review feedback (2026-10-06): read the changed source-admission, Claude setup-origin, artifact-budget/type and reward-only dimension passages against code; 586 affected Python tests and 25 verifier UI tests passed, with Ruff, four-file mypy, TypeScript, scoped eslint and single-head migration checks. Earlier baseline: reviewed local admission, harness phase policies, artifact expansion and partial grades against code; 579 canonical Python tests and 24 UI tests passed. Earlier Docker/browser evidence is separate; hosted acceptance remains deferred."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "packages/ge-core/tests/test_source_token_phase.py"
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

An exact trusted runtime receipt admits a private generated source task only to the local Docker bounded builder. Direct and grouped GCP source builds still require a published, accepted task version. Base-image pins persist in the job configuration across recovery. Codex, Claude Code and Gemini CLI have separate setup and inference hosts; an explicitly offline verifier remains offline. Source builds refuse harnesses without reviewed setup metadata, including uncatalogued installers and Antigravity CLI. Oracle and NOP do not need CLI downloads. Batch applies source-build setup admission only when its inspected task bundles contain source images, so ordinary prebuilt Antigravity tasks retain their existing launch path.

Claude's pinned Harbor installer uses native downloads from `downloads.claude.ai` on Debian and npm on Alpine. The obsolete `storage.googleapis.com` setup origin is removed. A real Docker probe on an arm64 client with the amd64 trusted egress sidecar under emulation installed Claude Code 2.1.7 and reported that version while a request to GCS port 443 failed. The probe used a dummy credential and cleaned up its containers and network; it did not run model inference or prove isolation from arbitrary task processes. Gemini uses nvm and npm for setup; its native Code Assist endpoint is declared in Google's [CLI server](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/code_assist/server.ts). Its configuration tests cover phase policy and refusal before build-state creation, without a live Gemini installation or inference claim.

The workbench shows reward-only dimensions, including `mean_score`, alongside partially explained GE dimensions, suppresses duplicate names, and keeps the reported aggregate grade.

Debian APT follows a DNS service record to `debian.map.fastlydns.net`; Codex setup metadata includes that exact CDN hostname, while inference hosts do not. A real Docker regression fetches metadata for curl, Node.js, npm and ripgrep under the release setup allowlist. Debian documents the [CDN-backed service records](https://deb.debian.org/index.html). This local dependency setup requires no cloud resources.

Harbor can retain a declared output directory rather than individual files. The output catalog indexes this trial's artifact subtree once by directory ancestors, under an independent output file and visit budget, then expands each declared directory once. Agent files that fill the 5,000-file run-folder cap do not displace directory outputs. Overlapping declarations preserve order and file deduplication. The shared bounded reader still enforces scrubbing and link refusal for local and stored trees. Deterministic list/read regressions cover 5,000 unrelated agent files and 12,000 unmatched or repeated directory declarations. Malformed manifest types are skipped without breaking valid output reads.

EC2 was retired on main. Its removed settings fixture and two EC2-only source-refusal cases are superseded by the supported direct/group GCP Batch private-refusal and accepted-source controls; their assertions remain intact.

Earlier browser evidence: a Codex trial reviewed the archived python-dotenv PR 662, retained its probe and review, and scored 1.0 on all five verifier dimensions without a trial exception; GE's validity gate remained unfinished. The current review pass uses PostgreSQL/CAS admission regressions, local artifact fixtures and UI tests. A browser check of an existing retained trial showed its aggregate, three named reported dimensions and output controls; that payload had no `mean_score`, which the causal UI regression covers. No new model trial or cloud resource changes were made.

Persisted Docker source-image pins participate in intent comparison, so an identical task submission replays the original job rather than conflicting after recovery.
