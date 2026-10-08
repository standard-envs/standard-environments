---
type: architecture
title: "Skill2Env portfolio API"
description: "Skill2Env portfolio API delivery boundary."
status: draft
tags: [skill2env, harbor]
sources:
  - resource: "services/api/src/ge_api/main.py"
verified:
  by: "claude/hf-compute-credential"
  at: "2026-10-07T13:30:10Z"
  details: "Studio settings (2026-10-07): scope check for the additive requested load-options response and unified settings form. Earlier: Compute credential review fix (2026-10-07): attestation only. services/jobs.py now checks a judge credential named on an exact-target or gateway submission through assert_usable_for_run, so a compute credential is refused there too; this note states nothing about how a named judge credential is admitted on submission, so no claim moves. Earlier: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; schemas.py changed only in the types of a self-hosted model's settings."
  method: "Studio settings (2026-10-07): searched this body for Studio, sampling, load_options, requested_load, ModelSettings and context length; read matching passages against the settings diff. Submission and harness notes updated below; other described request, roster and outcome contracts retain their shape. This is a scoped check, not a full re-verification. Earlier: Compute credential review fix (2026-10-07): read the jobs.py hunks (_named_judge_credential and its two call sites), then searched this note's body for judge credential, named credential and not runnable; the hits describe disclosure, the retry path and regrade, none the submission check. The rest of the note was not re-read. Earlier: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Earlier: Scoped default-authoring correction: read the changed runner account fallback, optional image settings, on-demand builder and cleanup passages against config.py, creator_image.py and both phase runtimes. The affected core/API/worker suite passes 1,457 checks with two deselected; scoped Ruff and five-file mypy pass. The real default helper build and Codex 0.146.0 fake-login startup probe pass with owned-resource cleanup, no model call and no cloud job. A fresh native-login local creation and actual-result portfolio/benchmark import passed. Its requested normal trial failed an authored Dockerfile test-count assertion before solver execution; no reward was produced. Read the newly added evidence passages against the retained receipts and actual task recipes. Hosted and browser acceptance remain pending. Earlier evidence: Scoped private-creation correction: read only the changed creation, receipt and execution passages against engine.py, both phase runtimes, TaskPostChecker, the importer and sandbox admission. The affected Skill2Env core/API/worker suite passes 1,445 checks with two deselected; seven-source-file mypy and Ruff pass. A local existing-task packaging check preserves the python-dotenv task recipes and its 42-file project archive, without trial rewards. Fresh authoring and hosted creation remain pending. Earlier evidence: Scoped ordinary-runner update: read only Skill2Env intake and deployment requirements against config.py, plugin image resolution and the ordinary Batch launch payload. Phase images are optional; Codex image and phase identities remain required. Hosted acceptance remains pending. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for sampling and reasoning; it names neither. The body was not otherwise re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Review follow-up (2026-10-06): read intake transaction ownership, whole-batch cancellation, sharing pagination and static readiness against their callers. Before-fix HTTP/PostgreSQL and FileCAS regressions reproduced each valid finding. All 440 affected API, 168 core intake and 58 settings/runner tests pass; three existing retained remote-purge HTTP controls also pass. A final atomic sharing-quota regression fails before and passes after; all 34 sharing/portfolio cases pass on the final write path. No cloud, migration or hosted acceptance."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/harbor-fork-chain.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/skill2env.py"
  - "services/api/tests/test_skill2env_intake_quota.py"
  - "services/api/tests/test_skill2env_intake_durability.py"
  - "services/api/tests/test_skill2env_sharing_quota.py"
  - "packages/ge-core/tests/plugins/skill2env/test_intake_before_store.py"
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

Owner-scoped routes expose bounded intake, conversion, cancellation, revalidation, task history and sharing intent. The importer saves structurally checked creations as private drafts with no validation timestamp; explicit revalidation requires passing Oracle/NOP evidence for the unchanged bytes. The existing private cache boundary covers all Skill2Env routes, including owner-specific reads and mutation errors. Keep `GE_SKILL2ENV__ENABLED` off until the subsequent worker plugin lifecycle layer is deployed and claims the registered conversion kind; this API layer alone queues work that the ordinary worker does not serve. Sharing records one exact version and explicit selected trials; it grants no publication authority. Selected terminal-run deletion uses an owner-bound preview and confirmation.

The upload route streams at most 32 MiB into a private intake spool beneath the configured bundle root. The host-boundary registry classifies the upload as temporary scratch beneath `GE_DATA_DIR`, which is a capped tmpfs on the hosted control plane. Its private directory is removed on exit, separately from owner-confirmed execution-folder cleanup. No whole-object read is admitted by either entry.

Source POST admission takes a fail-fast owner transaction advisory lock before downloads, CAS writes or upload streaming and spool creation. It reserves the parser's maximum of 128 MiB and 32 source records against 1 GiB and 256 retained records per owner. Preparation computes exact canonical manifest digests; all immutable source rows commit in a separate transaction before the first CAS write. The original request transaction holds its owner admission lock through persistence. Cancellation joins the entire bounded write batch before removing staging files. Rows meter actual planned snapshot bytes, and malformed historical sizes charge the full per-source bound. Cancellation, storage failure and later request rollback keep those committed rows charged, including incomplete snapshots; reclaiming their allowance requires operator review. Capacity and overlap refusals return HTTP 429. The shared sweep reports unknown objects and leaves them intact; this intake change neither deletes shared CAS data nor adds automatic orphan reclamation.

All 37 owner-admission regressions fail against the unguarded source routes and pass with admission restored, using actual PostgreSQL and production-shaped source snapshots for both configured local and hosted settings. Hosted storage uses the test CAS port; no cloud execution or GCS acceptance is claimed by these checks.

All three source POST routes require enabled Skill2Env and either configured GCP Batch execution with GCS or the existing local Docker diagnostic configuration. GCP intake requires the configured Batch estate, ordinary runner image and account, trusted egress sidecar, private network/subnetwork and a matching registry host for any Artifact Registry sidecar or explicit Codex image. Separate phase images, phase accounts and a Codex image are optional overrides; the host builds the bundled authoring Dockerfile when that image is absent. Isolation policy version 1 is the default. Owner admission and the runner share these static settings checks; dynamic image inspection and phase admission remain runner checks. Incomplete configurations still refuse downloads and snapshot writes; ZIP refusal precedes reading the upload stream or creating its spool. Docker intake and conversion require the exact lowercase local development environment and local task storage, matching the local runner before source intake, configuration, generation or revalidation admission. Read-only SkillHub search remains available while conversion is disabled. Source intake grants no execution authority; the worker still reserves and verifies each disposable VM phase.

The 2026-10-05 intake follow-up reproduced the configured GCP upload rejection on a fresh test database before the fix. After the fix, 72 intake, portfolio and receipt tests passed, including owner-scoped ZIP persistence and GitHub/SkillHub routes for both backends. The storage port used the test CAS; these checks do not establish live GCS persistence, VM execution or hosted owner quotas. Scoped Ruff and mypy passed. Live VM acceptance remains pending.

The OpenAPI upload operation declares its required raw binary ZIP body while the handler retains streamed size enforcement.

Deletion previews persist across API replicas and restart; atomic owner-scoped consumption accepts one confirmation. History paginates versions and runs independently in SQL, with separate limit/offset parameters, defaults of 50 and a maximum of 100. Stable ordering and full-family run selection preserve earlier-version attribution even when the current version is outside the returned page. Task-history API tests also omit purged runs and refuse foreign owners and ordinary tasks. Sharing-request history separately paginates in SQL with `limit`/`offset`, default 50 and maximum 100, retaining exact-version and owner scope with stable ordering. Creation takes a separate fail-fast owner transaction lock and caps retained sharing requests at 256 per owner across task versions, including withdrawn requests; overlap and quota refusals return HTTP 429.

Regrade and trial-analysis admission hold the retained source job before accepting dependent work. Confirmed deletion holds that job through cleanup and its outcome commit, and refuses sources feeding pending or running analyses. Waiting admissions recheck purged state before using evidence. Ordinary owners cannot list or open purged trials. Admin audit rows retain identity and spend, but their API responses withhold the Harbor result and disable analysis on both list and detail views. Successful deletion removes the selected trials' cached transcript projections and clears their artifact CAS roots so the sweep can exclude them, while retaining task roots, adjacent runs and audit tombstones; a failed cleanup retains those trial roots.

Revalidation uses the shared admission service and preserves its credential-free exact bundle request. Configuration returns the server model, effort and upload limit. Import fixtures retain the complete Harbor audit report written by the validator. The portfolio fixture now distinguishes passing deterministic checks from the unrun Harbor analyze quality check; its integrated test passes on the merged lower receipt contract.

Purged regrade jobs do not supersede a retained grade or outrank a surviving replacement. Analysis readiness also requires an unpurged source job, matching admission. Exact owner deletion has no age cutoff; the admin bulk sweep retains its separate minimum age. Owner deletion refuses completed graded public canonical runs, using exact task/digest membership and the shared public-task predicate; private and ungraded controls remain eligible. A public leaderboard regression checks the surviving score and round after refusal. Confirmation and each per-job cleanup transaction take the canonical publisher's existing task-identity locks before job locks, in qualified Harbor-name order. Publication that wins makes exact membership visible before the eligibility recheck; deletion that wins leaves a tombstone excluded from the later leaderboard.

Current group children awaiting result recovery cannot be selected for deletion. Recovery excludes tombstones and refreshes its admission under the job row lock. Automatic and operator group replacement and standalone agent retry admission lock and refresh the source and reject purged executions before creating retry work. Generation cancellation similarly locks and refreshes the job before writing intent, then refreshes generation progress before constructing its response. The waiting-owner regression checks the worker's committed stage, candidates and update timestamp together with terminal status. Independent PostgreSQL observers establish the exact waiting/backend relationship before the racing writer commits; both tests cancel pending tasks in finally blocks.

GitHub and SkillHub intake return retryable HTTP 503 for rate limits, upstream server failures and transport failures, including concurrent selected-file downloads. Malformed input remains HTTP 422. Source tests retain the actual streaming downloader with an in-process HTTP transport.

Generation, revalidation and the Tasks tool configuration use the existing immutable sidecar readiness setting introduced in the local-runtime layer. Missing or mutable references make the tool unavailable before admission. These checks now pass directly against the merged lower layer on an isolated migrated test database. No registry pulls, sandbox execution, cloud mutation or external credential access was part of this offline review batch.

Retained replacement trials keep their original agent source ineligible for owner deletion, including after grading completes. Preview and confirmation both refuse, and a later grading retry can still read the source. The concurrency cases for fresh regrades and analysis remain; the earlier completed-lineage deletion cases are replaced by pre-admission refusal checks because that source no longer qualifies for deletion.

Deleted CLI imports stop resolving both public snapshots and retained private originals before storage reads. Cached transcript reads also refuse purged jobs, including a stale cache row, for owners and public-task readers. The existing content sweep traces imported output references and private/public projection roots using the same column registry as live references. It also visits configured protected evidence storage. Private roots must match the import's recorded storage scope; unscoped historical originals belong only to the default store, and protected-store sweeps do not claim public or phase roots. The sweep reclaims only unreferenced purged-run roots and leaves shared manifests, live files and unknown objects intact. Storage repair excludes protected namespaces from public CAS replicas; only readable lane stores can satisfy that replica check.

Main's migration repair joins the original Skill2Env and gateway branches through merge revision `b980fe205c1b`. This branch preserves that canonical ancestry and runtime head, replacing its earlier temporary reparenting. Migration round-trip and ORM drift checks run against the merged graph on an isolated test database. Hosted execution acceptance remains pending.

The restack also preserves the complete outside-tool allowlist and classifies the upload under the existing `SCRATCH` contract. The host-boundary suite fails on malformed TOML and the obsolete `OPEN` classification; all 122 boundary checks pass after correction. All 97 core source-intake checks pass.

The generated OpenAPI candidate description now names structural creation as well
as explicit runtime validation; its fields and response shape remain unchanged.

The fresh default-authoring result passed the production importer and benchmark
services against actual local CAS and an isolated migrated PostgreSQL database.
It remained private and draft, kept validation/security timestamps empty, admitted
a first trial and appended its exact digest to an owned benchmark. Repeated import
returned the same task ID. These service checks do not attest the browser flow.

## Supplied project input (2026-10-07)

Generation admission accepts an optional public GitHub project descriptor with exact target/comparison SHAs and assignment through `GenerationOptions`. The existing JSONB options and frozen job request retain them. Both idempotency comparisons normalize persisted legacy option dictionaries through that model; changing a project or assignment conflicts with the original request key. No database migration is added.
