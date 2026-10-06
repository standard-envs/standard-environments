---
type: architecture
title: "Skill2Env portfolio API"
description: "Skill2Env portfolio API delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "services/api/src/ge_api/main.py"
verified:
  by: "codex/skill2env-portfolio-api"
  at: "2026-10-06T05:36:05Z"
  method: "Read-boundary follow-up (2026-10-06): read only purged trial list/detail display, shared Docker readiness and protected storage repair against their callers. Two admin-owner HTTP cases, two incompatible Docker cases and one protected-only CAS leaf fail before the fixes and pass after; ordinary-owner hiding, local admission, source-copy and lane controls pass. All 428 affected API, storage and core readiness tests pass; scoped mypy for three sources and Ruff pass. No migration, cloud change or hosted acceptance. Earlier: Final review follow-up (2026-10-06): read only cancellation progress, publication/deletion mutexes, purged replacement admission and Skill2Env cache boundaries against their callers. One cancellation, two real reused-digest publication races, three HTTP cache cases and one purged grader retry fail before their fixes and pass after; all 389 affected tests pass on isolated local PostgreSQL. Scoped mypy for four source files and Ruff pass. No migration, cloud change or hosted acceptance. Earlier: Cancellation/publication follow-up (2026-10-06): read the generation refresh after the held job lock and the publisher task-identity mutex in owner confirmation. The enhanced cancellation case and both real reused-digest publisher races fail before their fixes and pass after. All 246 affected API, deletion, storage and artifact tests pass; scoped mypy for two source files and Ruff pass. No migration, cloud change or hosted acceptance. Earlier: Review follow-up (2026-10-06): read shared static readiness, cached transcript deletion and namespace-scoped protected evidence sweeping against their callers. Eight network, two HTTP transcript and three separate-FileCAS cases fail before their fixes and pass after. All 592 combined affected and migration tests pass on the canonical main merge graph; scoped mypy for seven files and Ruff pass. No fresh hosted or model acceptance. Earlier: Source quota follow-up: read all three admission calls, advisory transaction lock and owner usage aggregate against the bounded parser; 37 regressions fail before the fix and pass afterward, and 361 affected API, source and host-boundary checks pass. No migration, cloud change or fresh hosted acceptance. Earlier: Read owner API, retained regrade eligibility, imported output readers and CAS root tracing against current main; 137 targeted and migration cases pass. Six retention cases fail before their fixes, the private-original case fails without its tombstone guard, and both head checks fail before migration repair. Historical offline checks below remain scoped; no new hosted or model acceptance was run."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/skill2env.py"
  - "services/api/tests/test_skill2env_intake_quota.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/contracts.py"
  - "services/api/tests/test_api_second_wave.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/src/ge_api/services/trial_policy.py"
  - "packages/ge-core/src/ge_core/plugins/skill2env/sources.py"
  - "packages/ge-core/tests/control_plane_allowlist.toml"
  - "services/api/openapi.json"
  - "services/api/src/ge_api/main.py"
  - "services/api/src/ge_api/routers/owned_run_deletion.py"
  - "services/api/src/ge_api/routers/skill2env.py"
  - "services/api/src/ge_api/services/owned_run_deletion.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/trial_analysis.py"
  - "services/api/tests/test_owned_run_deletion_feedback.py"
  - "services/api/tests/test_skill2env_intake_feedback.py"
  - "services/api/tests/test_skill2env_portfolio.py"
  - "services/api/tests/test_skill2env_684_retention.py"
---

Owner-scoped routes expose bounded intake, conversion, cancellation, revalidation, task history and sharing intent. The existing private cache boundary covers all Skill2Env routes, including owner-specific reads and mutation errors. Sharing records one exact version and explicit selected trials; it grants no publication authority. Selected terminal-run deletion uses an owner-bound preview and confirmation.

The upload route streams at most 32 MiB into a private intake spool beneath the configured bundle root. The host-boundary registry classifies the upload as temporary scratch beneath `GE_DATA_DIR`, which is a capped tmpfs on the hosted control plane. Its private directory is removed on exit, separately from owner-confirmed execution-folder cleanup. No whole-object read is admitted by either entry.

Source POST admission takes a fail-fast owner transaction advisory lock before downloads, CAS writes or upload streaming and spool creation. It reserves the parser's shared maximum of 128 MiB and 32 source records against 1 GiB and 256 retained records per owner; successful source rows meter actual snapshot bytes, and malformed historical sizes charge the full per-source bound. The lock remains until request commit or rollback. Capacity and overlap refusals return HTTP 429 with an operator-review or retry message. Independent PostgreSQL sessions verify overlap refusal, different-owner admission and capacity rechecks after commit; every intake route refuses before I/O when its row or byte allowance is exhausted. Infrastructure failures can leave unrooted CAS objects for the existing sweep; this admission bounds successful retained source roots and does not replace orphan cleanup or provide a billing ledger.

All 37 owner-admission regressions fail against the unguarded source routes and pass with admission restored, using actual PostgreSQL and production-shaped source snapshots for both configured local and hosted settings. Hosted storage uses the test CAS port; no cloud execution or GCS acceptance is claimed by these checks.

All three source POST routes require enabled Skill2Env and either configured GCP Batch execution with GCS or the existing local Docker diagnostic configuration. GCP intake requires immutable phase and creator images, distinct phase identities, isolation policy version 1, the Batch estate, its trusted egress sidecar and a private network/subnetwork. Owner admission and the runner share these static settings checks; dynamic image inspection and phase admission remain runner checks. Incomplete configurations still refuse downloads and snapshot writes; ZIP refusal precedes reading the upload stream or creating its spool. Docker conversion requires the exact local development environment and local task storage, matching the local runner before configuration, generation or revalidation admission. Read-only SkillHub search remains available while conversion is disabled. Source intake grants no execution authority; the worker still reserves and verifies each disposable VM phase.

The 2026-10-05 intake follow-up reproduced the configured GCP upload rejection on a fresh test database before the fix. After the fix, 72 intake, portfolio and receipt tests passed, including owner-scoped ZIP persistence and GitHub/SkillHub routes for both backends. The storage port used the test CAS; these checks do not establish live GCS persistence, VM execution or hosted owner quotas. Scoped Ruff and mypy passed. Live VM acceptance remains pending.

The OpenAPI upload operation declares its required raw binary ZIP body while the handler retains streamed size enforcement.

Deletion previews persist across API replicas and restart; atomic owner-scoped consumption accepts one confirmation. Task-history API tests retain earlier-version attribution, omit purged runs and refuse foreign owners and ordinary tasks.

Regrade and trial-analysis admission hold the retained source job before accepting dependent work. Confirmed deletion holds that job through cleanup and its outcome commit, and refuses sources feeding pending or running analyses. Waiting admissions recheck purged state before using evidence. Ordinary owners cannot list or open purged trials. Admin audit rows retain identity and spend, but their API responses withhold the Harbor result and disable analysis on both list and detail views. Successful deletion removes the selected trials' cached transcript projections and clears their artifact CAS roots so the sweep can exclude them, while retaining task roots, adjacent runs and audit tombstones; a failed cleanup retains those trial roots.

Revalidation uses the shared admission service and preserves its credential-free exact bundle request. Configuration returns the server model, effort and upload limit. Import fixtures retain the complete Harbor audit report written by the validator. The portfolio fixture now distinguishes passing deterministic checks from the unrun Harbor analyze quality check; its integrated test passes on the merged lower receipt contract.

Purged regrade jobs do not supersede a retained grade or outrank a surviving replacement. Analysis readiness also requires an unpurged source job, matching admission. Exact owner deletion has no age cutoff; the admin bulk sweep retains its separate minimum age. Owner deletion refuses completed graded public canonical runs, using exact task/digest membership and the shared public-task predicate; private and ungraded controls remain eligible. A public leaderboard regression checks the surviving score and round after refusal. Confirmation and each per-job cleanup transaction take the canonical publisher's existing task-identity locks before job locks, in qualified Harbor-name order. Publication that wins makes exact membership visible before the eligibility recheck; deletion that wins leaves a tombstone excluded from the later leaderboard.

Current group children awaiting result recovery cannot be selected for deletion. Recovery excludes tombstones and refreshes its admission under the job row lock. Automatic and operator replacement admission likewise locks and refreshes the source and rejects purged executions before creating retry work. Generation cancellation similarly locks and refreshes the job before writing intent, then refreshes generation progress before constructing its response. The waiting-owner regression checks the worker's committed stage, candidates and update timestamp together with terminal status. Independent PostgreSQL observers establish the exact waiting/backend relationship before the racing writer commits; both tests cancel pending tasks in finally blocks.

GitHub and SkillHub intake return retryable HTTP 503 for rate limits, upstream server failures and transport failures, including concurrent selected-file downloads. Malformed input remains HTTP 422. Source tests retain the actual streaming downloader with an in-process HTTP transport.

Generation, revalidation and the Tasks tool configuration use the existing immutable sidecar readiness setting introduced in the local-runtime layer. Missing or mutable references make the tool unavailable before admission. These checks now pass directly against the merged lower layer on an isolated migrated test database. No registry pulls, sandbox execution, cloud mutation or external credential access was part of this offline review batch.

Retained replacement trials keep their original agent source ineligible for owner deletion, including after grading completes. Preview and confirmation both refuse, and a later grading retry can still read the source. The concurrency cases for fresh regrades and analysis remain; the earlier completed-lineage deletion cases are replaced by pre-admission refusal checks because that source no longer qualifies for deletion.

Deleted CLI imports stop resolving both public snapshots and retained private originals before storage reads. Cached transcript reads also refuse purged jobs, including a stale cache row, for owners and public-task readers. The existing content sweep traces imported output references and private/public projection roots using the same column registry as live references. It also visits configured protected evidence storage. Private roots must match the import's recorded storage scope; unscoped historical originals belong only to the default store, and protected-store sweeps do not claim public or phase roots. The sweep reclaims only unreferenced purged-run roots and leaves shared manifests, live files and unknown objects intact. Storage repair excludes protected namespaces from public CAS replicas; only readable lane stores can satisfy that replica check.

Main's migration repair joins the original Skill2Env and gateway branches through merge revision `b980fe205c1b`. This branch preserves that canonical ancestry and runtime head, replacing its earlier temporary reparenting. Migration round-trip and ORM drift checks run against the merged graph on an isolated test database. Hosted execution acceptance remains pending.

The restack also preserves the complete outside-tool allowlist and classifies the upload under the existing `SCRATCH` contract. The host-boundary suite fails on malformed TOML and the obsolete `OPEN` classification; all 122 boundary checks pass after correction. All 97 core source-intake checks pass.
