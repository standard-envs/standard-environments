---
type: architecture
title: "Local generated-task Harbor runs"
description: "Local generated-task Harbor runs delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/local_runner.py"
verified:
  - by: "claude/self-service-api-keys"
    at: "2026-10-09T21:00:00Z"
    method: "Comment wording (2026-10-09): searched this note for the sign-in picture host comment in harness_releases.py; the only change drops a date from that comment, so no claim moves. The rest of the note was not re-read."
    status: pass
  - by: "claude/skill-overlays"
    at: "2026-10-09T01:40:00Z"
    method: "Attestation only (skill overlays, 2026-10-08): test_local_runner.py gains test_injected_skills_ride_beside_the_admitted_route for local_runner._route_identity, which now ignores agents[].skills as it ignores kwargs. Searched the body for route identity, kwargs and admitted route: it states the hosts a route admits, not which agent-entry keys the identity check compares, so no claim moves. Not re-read otherwise."
    status: pass
  - by: "claude/on-demand-agent-hosts"
    at: "2026-10-08T22:00:00Z"
    method: "On-demand agent hosts (2026-10-08): read the changed sentence against local_runner._render_config, harness_hosts.py and test_harness_setup_feedback.py / test_harness_host_coverage.py. The rest of the note was not re-read."
    status: pass
  - by: "codex/skill2env"
    at: "2026-10-04T07:30:01Z"
    method: "Earlier baseline: reviewed local admission, harness phase policies, artifact expansion and partial grades against code; 579 canonical Python tests and 24 UI tests passed. Docker/browser evidence is separate; hosted acceptance remains deferred."
    status: pass
  - by: "codex/skill2env"
    at: "2026-10-06T15:00:33Z"
    method: "Scoped review: read receipt reuse, lane scope, helper admission/persistence/staging, retry recovery and output metadata budgeting against code; 707 affected Python tests passed, including grouped intent and migrations, with Ruff and seven-file mypy. Real owned Docker probes verified registry resolution/staging and recovery before configuration, not a full trial. Previous 586-test and 25-UI-test evidence is historical; no UI retest or hosted acceptance is claimed."
    status: pass
  - by: "codex/skill2env"
    at: "2026-10-06T15:27:02Z"
    method: "Scoped Gemini origin review: removed only the shared Google API inference host; the rendered-policy regression failed before and 301 affected core tests passed after using root pytest isolation. Ruff, touched mypy and the full formatter passed. Real Docker HTTPS reachability and the offline v0.40.0 user-info fallback probes passed; no full Gemini login, model trial or hosted acceptance is claimed."
    status: pass
  - by: "codex/skill2env"
    at: "2026-10-06T15:59:54Z"
    method: "Scoped declared-output quota review: local and stored readers filter accepted directory prefixes before member accounting, with shared declaration validation. Eight undeclared-file list/read regressions and two manifest-order regressions failed before their fixes; 248 affected artifact and migration tests passed after. Ruff, touched mypy and the full formatter passed. Traversal bounds remain independent; native credential policy and earlier acceptance claims are unchanged."
    status: pass
  - by: "codex/skill2env"
    at: "2026-10-06T16:25:55Z"
    method: "Scoped materialized-output quota review: existing safe stat and output-file size checks now precede member accounting for direct and expanded declarations. Sixteen successful-collection local/CAS list/read regressions failed before; 264 affected artifact/API/migration tests passed after, with Ruff, touched mypy and the full formatter. Earlier acceptance events and native credential behavior are unchanged."
    status: pass
  - by: "claude/self-hosted-comparable"
    at: "2026-10-06T19:24:06Z"
    method: "Attestation only (self-hosted names, 2026-10-06): no note text changes; local_runner.py accepts one more reviewed model-name shape (self-hosted/<model id>). Searched the body for self-hosted, alias, gateway and model name; nothing states which model names the runner accepts. The body was not otherwise re-read."
    status: pass
  - by: "codex/skill2env"
    at: "2026-10-06T23:52:12Z"
    method: "Scoped source admission: read the changed private-execution paragraph against sandbox._approved_sources and runtime_validated_tasks. Direct/group GCP private-source regressions failed before the fix; 53 receipt, portfolio and runner checks pass after. Four real Docker source-builder checks passed separately; no hosted conversion or new model trial is claimed. Earlier evidence retains its original scope."
    status: pass
  - by: "codex/skill2env-ordinary-runner"
    at: "2026-10-07T00:54:08Z"
    method: "Read only the private-source admission paragraph against runnable_generated_tasks and both sandbox call paths. Exact creation receipts permit first Docker/GCP standalone and grouped trials without setting runtime validation or sharing approval. Core/API/worker checks pass 1,445 with two deselected; this is not hosted acceptance."
    status: pass
  - by: "claude/agent-compaction-switch"
    at: "2026-10-07T11:55:55Z"
    method: "Compaction switch (2026-10-07): searched this note for local_runner.py, test_local_runner.py, test_run_groups_api.py and for compaction, channel kwargs and intent-digest wording; it states nothing the change alters; the body was not re-read."
    status: pass
  - by: "claude/trial-page-grader-details"
    at: "2026-10-07T16:55:19Z"
    method: "Attestation only (trial page wording, 2026-10-07): read the one sentence about the workbench's reward-only dimensions against verifier-panel/module.tsx; the change adds a state for a single score with no details and rewords two lines, and the tests for reward-only dimensions, mean_score and the reported aggregate pass unchanged; the rest of the body was not re-read."
    status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/skill2env.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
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

An exact trusted creation or runtime receipt admits an owned private generated source task to Docker and GCP Batch; a creation receipt permits the first trial without claiming validation. Direct and grouped submissions retain the same pinned-base and build-network checks; a missing or invalidated receipt requires revalidation. The task remains private and draft, without sharing approval. Base-image pins persist in the job configuration across recovery. Codex, Claude Code and Gemini CLI have separate setup and inference hosts; an explicitly offline verifier remains offline. Since 2026-10-08 any offered harness with a knowable model host builds on demand. `harness_hosts` derives setup hosts: shared installer hosts, the installer URLs in its pinned source (install methods, install-named constants, install commands; never docs or API URLs or a provider's endpoint), and any release row's setup hosts. `run_hosts` gives the agent phase only the run's admitted route: the gateway host, a BYO route's base URL, or the endpoint of the model's provider when the harness accepts it, plus a release row's sign-in hosts (on a gateway or BYO route, not a release row's vendor API). No agent's model host opens at setup. Seven vendor CLIs whose model calls go to an unreviewed service (acp, cortex-code, cursor-cli, devin, eve, langgraph, rovodev-cli) and any harness with no provider-support row are refused. Before that, source builds refused every harness but Codex, Claude Code and Gemini CLI. Oracle and NOP do not need CLI downloads. Batch applies source-build setup admission only when its inspected task bundles contain source images, so ordinary prebuilt Antigravity tasks retain their existing launch path.

The receipt service owns the exact task-and-digest validation predicate for both single checks and batched admission. A group reads generated origins once; ordinary tasks retain their existing admission rules. The Docker lane registry declares source pins as task-scoped, alongside its image and resource mappings.

Local source admission freezes the configured trusted egress helper into the job's existing image rows. Tagged configuration uses the platform registry resolver and application ADC once per admission group; pinned configuration skips that lookup. Missing or unreadable bootstrap configuration refuses the source run. Ordinary prebuilt local runs do not depend on this lookup. Reloaded jobs retain both source dependencies and the helper pin, and the existing image stager supplies the builder alias plus Harbor's default-platform alias. A real arm64 Docker probe resolved the configured tag and staged its amd64 pin under emulation into two initially absent, owned aliases, verifying the registry digest and removing both aliases afterward. Shared aliases were preserved; this was not a fresh-daemon or full-trial check.

After the existing ACTIVE/UNKNOWN runtime fence excludes a live Harbor process, local retry recovers only `.image-builds/<job-id>` through the existing journal cleanup. Cleanup failure preserves retry evidence and refuses a new launch. A real Docker recovery probe reclaimed its owned container, internal network, image and production builder journal before configuration; it stopped before Harbor or model execution. Neither probe created cloud resources or changed IAM, settings or vault material.

Claude's pinned Harbor installer uses native downloads from `downloads.claude.ai` on Debian and npm on Alpine. The obsolete `storage.googleapis.com` setup origin is removed. A real Docker probe on an arm64 client with the amd64 trusted egress sidecar under emulation installed Claude Code 2.1.7 and reported that version while a request to GCS port 443 failed. The probe used a dummy credential and cleaned up its containers and network; it did not run model inference or prove isolation from arbitrary task processes. Gemini uses nvm and npm for setup; its native Code Assist endpoint is declared in Google's [CLI server](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/code_assist/server.ts). Its configuration tests cover phase policy and refusal before build-state creation, without a live Gemini installation or inference claim.

Gemini's local source-run inference allowlist excludes `www.googleapis.com`, which also serves the [GCS JSON API](https://docs.cloud.google.com/storage/docs/request-endpoints). Token refresh and Gemini inference retain their service hosts. The CLI's optional account-email cache cannot fetch user info from that origin; the [v0.40.0 helper](https://github.com/google-gemini/gemini-cli/blob/v0.40.0/packages/core/src/code_assist/oauth2.ts) logs a failed fetch and returns. An offline probe of that helper confirmed the fallback with fake data. A real Docker probe blocked HTTPS to `www.googleapis.com` and `storage.googleapis.com` while `oauth2.googleapis.com`, `cloudcode-pa.googleapis.com` and `generativelanguage.googleapis.com` returned HTTP 404. It used no credentials or model calls, cleaned up its owned containers and network, and did not validate a full Gemini login or trial.

The workbench shows reward-only dimensions, including `mean_score`, alongside partially explained GE dimensions, suppresses duplicate names, and keeps the reported aggregate grade.

Debian APT follows a DNS service record to `debian.map.fastlydns.net`; Codex setup metadata includes that exact CDN hostname, while inference hosts do not. A real Docker regression fetches metadata for curl, Node.js, npm and ripgrep under the release setup allowlist. Debian documents the [CDN-backed service records](https://deb.debian.org/index.html). This local dependency setup requires no cloud resources.

Harbor can retain a declared output directory rather than individual files. The output catalog validates declarations once and indexes files under accepted directory prefixes before applying its output-member quota. Undeclared files under the artifact subtree cannot spend that quota. Matching candidates remain within the local traversal bounds or the stored layer manifest's 32 MiB limit; the catalog applies the member quota in manifest order. Before counting a member, the catalog applies the existing safe stat and output-file size checks to direct declarations and directory members alike. Successful collection does not override those reader checks; archive contents retain their separate validation. The reader retains its separate traversal visit and depth bounds, then expands each declared directory once. Agent files that fill the 5,000-file run-folder cap do not displace directory outputs. Only the root `artifacts/manifest.json` metadata is excluded from the output-member budget; nested user files with that name still count, and the ordinary run folder still exposes the root manifest. Overlapping declarations preserve order and file deduplication. The shared bounded reader still enforces scrubbing and link refusal for local and stored trees. Deterministic list/read regressions cover 5,000 unrelated agent files and 12,000 unmatched or repeated directory declarations. Malformed manifest types are skipped without breaking valid output reads.

EC2 was retired on main. Its removed settings fixture and two EC2-only source-refusal cases are superseded by the supported direct/group GCP Batch runtime-receipt and accepted-source controls. Invalid receipts are refused before external work.

Earlier browser evidence: a Codex trial reviewed the archived python-dotenv PR 662, retained its probe and review, and scored 1.0 on all five verifier dimensions without a trial exception; GE's validity gate remained unfinished. The current review pass uses PostgreSQL/CAS admission regressions, local artifact fixtures and UI tests. A browser check of an existing retained trial showed its aggregate, three named reported dimensions and output controls; that payload had no `mean_score`, which the causal UI regression covers. No new model trial or cloud resource changes were made.

Persisted Docker source-image pins participate in intent comparison, so an identical task submission replays the original job rather than conflicting after recovery.

## Score presentation

The shared verifier panel labels a reported scalar reward as Scored even when no criterion report exists. It keeps validity-gate state separate and optionally displays the task-declared grading method. This presentation applies to Docker and GCP Batch trials, including generated tasks; it grants no receipt or private-task access.
