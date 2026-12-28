---
type: adr
title: "ADR-0007: The Platform LiteLLM Gateway Runs on Cloud Run with a Cloud SQL Key Store"
description: "Architectural Decision Record: the budgeted-virtual-key gateway every lane dials is a Cloud Run service backed by Cloud SQL Postgres, replacing a laptop gateway that GCP Batch VMs could not reach and that silently produced zero-call trials scored 0."
resource: "infra/litellm/gcp/main.tf"
tags:
  - adr
  - litellm
  - model-gateway
  - cloud-run
  - cloud-sql
  - gcp-batch
  - metering
timestamp: "2026-10-11T17:37:40Z"
status: stable
sources:
  - "infra/litellm/gcp/main.tf"
  - "infra/litellm/config.yaml"
  - "packages/ge-core/src/ge_core/config.py"
  - "packages/ge-core/src/ge_core/adapters/litellm_proxy.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/api/src/ge_api/services/sandbox.py"
verified:
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T04:34:30Z"
    method: "Searched the body for unreachable, admission and retryable; the hits are the cloud-unreachable gateway host rule, which sandbox.py does not change. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for sampling, reasoning and litellm_params; it names none. The body was not otherwise re-read. Earlier: Read the note's gateway, registration and litellm_proxy passages; none describes registration concurrency or how a management-call error is classified. Earlier: Read the note's error, refusal and litellm_proxy passages; none describes how a failed gateway management call is reported. Earlier: Docs folded into okf (2026-10-03): attestation only for the rest of the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). The validator resolves the new inline links. Earlier: Local Docker public digests (2026-10-02): attestation only: re-read the source-build and 232 paragraphs against sandbox.py; the change touches Docker-lane image admission alone, and gateway_reach_reasons and the gcpbatch path are unchanged. Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's only change is the version window, which no claim here names."
    details: "Attestation only (task storage unreachable, 2026-10-12): sandbox.py adds TaskStorageUnreachable at admission's view entry; the gateway reachability refusal this note describes is unchanged. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; litellm_proxy.py changed only in the self-hosted ModelRegistration payload. Earlier: Registration race (2026-10-05): gateway registrations became one at a time and a 'saved to the database' 500 counts as registered; this note says nothing about registration concurrency or management-call errors, so its body is unchanged. Earlier: Refusal logging (2026-10-05): LiteLlmProxyError gained a scrubbed detail field and the self-hosted refresh logs each refused model; this note states nothing about management-call errors, so its body is unchanged. Earlier: Docs folded into okf (2026-10-03): the source image approval and source-build networking links now point at the OKF notes those pages became (okf/architectures/source-image-approval.md, source-build-network.md). No other text changed. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no gateway or Cloud Run claim here moved; read against the diff. Earlier: Attestation only (parity lane C, 2026-09-30): config.py gained only the derived Settings.cli_home_root property (secrets_root/cli-homes); re-read the gateway settings this ADR cites, nothing it records changed. Earlier: Harness release sync (2026-09-30): service.py gained JobService.sync_harness_releases, which only upserts harness_releases from npm; nothing in this ADR's gateway decision reads or changes with it. Earlier: Invite friends (2026-09-25): re-read Decision and Consequences against config.py's diff. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions layer 2 (2026-09-23): config.py gained two top-level Settings fields, harness_versions_enabled (default off) and harness_version_window (default 20), for the harness version picker; re-read the settings this note documents, none of them changed. Earlier: ticket 472 (2026-09-22): service.py changed only in `_recheck_image_publish` (the publish ceiling is applied after the poll, to an in-flight publish only); re-read this note's mapped sections against that change, nothing it documents is affected. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); 420 revert: the Cloud Scheduler job the ticket recommended is restored and the worker-owned sync is gone; the gateway's own design is unchanged. Earlier: re-reviewed, nothing this note documents changed. Earlier: Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: ticket 418: worker gateway-route release retries back off per route (min(2**attempts, 300)s, worker-local) and escalate to ERROR once; LiteLlmProxyClient keeps the scrubbed identity-token failure cause instead of 'from None' (worker suite 19 focused green, proxy suite 44 green); Cloud Run identity flow itself unchanged; then as before: PR357 source review: the ADR was reconciled with the inference-only runtime facade and IAM-only management topology. Live apply remains pending."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:37:40Z"
    details: "Attestation only (in-app plugins, 2026-10-11): no text changes; the worker gains a plugin_run branch that allocates no gateway route. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; litellm_proxy.py changed only in the self-hosted ModelRegistration payload. Earlier: Registration race (2026-10-05): gateway registrations became one at a time and a 'saved to the database' 500 counts as registered; this note says nothing about registration concurrency or management-call errors, so its body is unchanged. Earlier: Refusal logging (2026-10-05): LiteLlmProxyError gained a scrubbed detail field and the self-hosted refresh logs each refused model; this note states nothing about management-call errors, so its body is unchanged. Earlier: Docs folded into okf (2026-10-03): the source image approval and source-build networking links now point at the OKF notes those pages became (okf/architectures/source-image-approval.md, source-build-network.md). No other text changed. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no gateway or Cloud Run claim here moved; read against the diff. Earlier: Attestation only (parity lane C, 2026-09-30): config.py gained only the derived Settings.cli_home_root property (secrets_root/cli-homes); re-read the gateway settings this ADR cites, nothing it records changed. Earlier: Harness release sync (2026-09-30): service.py gained JobService.sync_harness_releases, which only upserts harness_releases from npm; nothing in this ADR's gateway decision reads or changes with it. Earlier: Invite friends (2026-09-25): re-read Decision and Consequences against config.py's diff. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions layer 2 (2026-09-23): config.py gained two top-level Settings fields, harness_versions_enabled (default off) and harness_version_window (default 20), for the harness version picker; re-read the settings this note documents, none of them changed. Earlier: ticket 472 (2026-09-22): service.py changed only in `_recheck_image_publish` (the publish ceiling is applied after the poll, to an in-flight publish only); re-read this note's mapped sections against that change, nothing it documents is affected. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); 420 revert: the Cloud Scheduler job the ticket recommended is restored and the worker-owned sync is gone; the gateway's own design is unchanged. Earlier: re-reviewed, nothing this note documents changed. Earlier: Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: ticket 418: worker gateway-route release retries back off per route (min(2**attempts, 300)s, worker-local) and escalate to ERROR once; LiteLlmProxyClient keeps the scrubbed identity-token failure cause instead of 'from None' (worker suite 19 focused green, proxy suite 44 green); Cloud Run identity flow itself unchanged; then as before: PR357 source review: the ADR was reconciled with the inference-only runtime facade and IAM-only management topology. Live apply remains pending."
    method: "Searched this note for plugin, analysis, kinds and gateway route allocation; nothing it decides covers plugin runs, which run on an admin's own credential like a BYO run. Not re-read otherwise. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for sampling, reasoning and litellm_params; it names none. The body was not otherwise re-read. Earlier: Read the note's gateway, registration and litellm_proxy passages; none describes registration concurrency or how a management-call error is classified. Earlier: Read the note's error, refusal and litellm_proxy passages; none describes how a failed gateway management call is reported. Earlier: Docs folded into okf (2026-10-03): attestation only for the rest of the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). The validator resolves the new inline links. Earlier: Local Docker public digests (2026-10-02): attestation only: re-read the source-build and 232 paragraphs against sandbox.py; the change touches Docker-lane image admission alone, and gateway_reach_reasons and the gcpbatch path are unchanged. Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's only change is the version window, which no claim here names."
    status: pass
related:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
  - "okf/architectures/platform-gateway.md"
  - "okf/runbooks/platform-gateway-cloud-run.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
---

# ADR-0007: The Platform LiteLLM Gateway Runs on Cloud Run with a Cloud SQL Key Store

## Status

Accepted, applied to `general-envs-poc-20260824` on 2026-09-03.

## Date

2026-09-03

## Context

ADR-0003 made LiteLLM the platform-funded model route: the worker mints one
budgeted virtual key per job, the agent spends against it, the worker revokes
it. Until this decision the only LiteLLM instance ran on the developer laptop
(`mise run litellm`, port 4000) and the address handed to agent containers was
`GE_METER__LITELLM_RUNTIME_BASE_URL=http://host.docker.internal:4000`.

That address is one value for every lane, and it resolves only inside Docker
Desktop. On 2026-09-03 fourteen `gcpbatch` trials booted, placed and graded
correctly, and every agent made zero model calls: the VM could not connect to
`host.docker.internal`, the harness exited 0, and the verifier scored the empty
answer 0. Nothing at submit or at claim checked whether the lane could dial the
gateway, so the platform reported "complete, 0" for what was a configuration
fault (ticket 166).

Two things had to change: the gateway needs an address every lane can reach,
and the platform must refuse, loudly, a lane it cannot serve.

## Decision

1. **Separate management and runtime origins.** LiteLLM runs as an IAM-only
   Cloud Run v2 service (`ge-litellm-<env>`). A public service
   (`ge-litellm-<env>-runtime`) forwards only explicit inference routes. It has
   no master key, provider credential, database access, or secret mount.
2. **Cloud SQL Postgres holds the keys.** Virtual keys, their budgets and spend,
   and the self-hosted models registered through the relay (ADR-0006) live in
   LiteLLM's own Postgres. Cloud Run instances are ephemeral and horizontally
   scaled, so the store must be outside the container: a `db-f1-micro`
   Postgres 16 instance on the Cloud SQL Enterprise edition, reached over the
   Cloud SQL connector socket. "Enterprise" is the ordinary edition; Enterprise
   Plus, the API default, refuses shared-core tiers and costs an order of
   magnitude more.
3. **Digest-pinned image, mirrored.** Cloud Run pulls only from Artifact
   Registry, so `ghcr.io/berriai/litellm` (`litellm-database` before v1.112.9, for which upstream
   publishes no such image) is mirrored into the `ge`
   repository and referenced by its Artifact Registry digest, at the same version
   as `infra/litellm/pyproject.toml` (v1.97.0 at this decision, v1.100.4 from 2026-10-12, v1.109.0 from 2026-11-21,
   v1.112.9 since 2026-12-28).
   Since STA-382 (extended in `F-litellm-pydantic-cves`) the gateway runs `litellm-proxy`,
   that mirror with FastAPI and Pydantic (`pydantic`, `pydantic-core`, `typing-inspection`,
   `typing-extensions`), and since 2026-12-22 `dnspython`, `filelock` and `oauthlib`, replaced by
   the versions `infra/litellm/uv.lock` locks
   (GHSA-f56c-v883-vx8r, CVE-2026-133424, CVE-2026-133429), built by
   `scripts/build_litellm_proxy_image.py`.
4. **Secrets in Secret Manager.** The master key is generated by Terraform. The
   gateway and the catalog-sync jobs named below read it, and the operator reads it
   into their shell to give every API and worker process the
   `GE_METER__LITELLM_MASTER_KEY` it makes gateway management calls with; on the
   main VM that copy lives in `control-plane.env`. The OpenRouter key, database URL
   and rendered `config.yaml` are secrets the service account can read and nothing
   else can. Later rows of `secret_ids` follow the same rule: `callbacks`, the
   gateway's Python callback modules mounted at `/callbacks` (2026-11-07, #1624),
   and the hook token it sends the API for a saved key (2026-11-10, #1724). Since
   2026-09-10 (#341) the catalog-sync account also reads two secrets
   (`catalog_sync_reads`): the CheaperInference key (2026-09-10, #338), which the
   CheaperInference sync job takes as `CI_API_KEY`, and the master key, which that
   job and, since 2026-11-07 (#1623), the OpenRouter sync job take as
   `GE_METER__LITELLM_MASTER_KEY`. Since 2026-11-30 every secret version sets
   `deletion_policy = "ABANDON"`, so replacing one leaves the version the serving
   revision mounts in Secret Manager; Deploy's `scripts/terraform_roots.py
   check-plan` refuses a saved plan that destroys a version whose state holds
   another policy, or leaves one on a policy other than `ABANDON`.
5. **Lane-aware addresses remain for development.**
   `GE_METER__LITELLM_RUNTIME_BASE_URLS` maps a lane to its own runtime origin
   (`{"gcpbatch": "https://<tunnel>"}`) so a laptop gateway plus an `ngrok`
   tunnel still works. It is a registry, not a branch: one row per lane.
6. **Refuse what cannot be routed.** `MeterSettings.cloud_unreachable_host()`
   names a gateway host a cloud VM could never dial (`host.docker.internal`,
   `localhost`, `*.localhost`, loopback, link-local, unspecified). Submit
   refuses a gcpbatch gateway run with that host and names the env key; the
   worker refuses at claim before minting a key, as `environment_configuration`,
   not retryable, because retries bypass submit. VPC addresses (`10.x`) are
   allowed since a gateway inside `ge-batch-vpc` is a legitimate shape.
7. **One provider-price freshness rule.** CheaperInference platform catalog
   visibility and user-funded admission both require pricing observed less than
   24 hours ago and no more than five minutes in the future.

## Auth/BYOK configuration amendment (2026-09-05)

The PR11 foundation adds `connector_enforcement = "REQUIRED"`,
`ssl_mode = "ENCRYPTED_ONLY"` and both Terraform and Cloud SQL API database
deletion protection. The existing Cloud Run connector socket and client IAM role
remain the connection path. The checked-in configuration still disables LiteLLM
backups and exposes one public HTTP origin for inference and administration.
The single public origin ended with the management isolation amendment below
(2026-09-13), and since 2026-11-08 (#1650) the checked-in configuration enables
backups with point-in-time recovery (`backup_configuration` in `main.tf`), which
does not by itself show that a backup has run.

This amendment records inspected configuration and passing local mock-provider
checks only. The historical live-apply verification above does not verify these
new settings. A protected live plan review, connector checks, management isolation,
approved recovery policy and isolated restore remain required before PR11 acceptance;
the [gateway runbook](../runbooks/platform-gateway-cloud-run.md#7-authbyok-hardening-and-recovery-gates)
records those gates. No infrastructure apply or key/salt rotation accompanied this
amendment.

## Management isolation amendment (2026-09-13)

The public-origin decision is superseded. API, worker, and catalog-sync calls
to LiteLLM require Cloud Run IAM and the LiteLLM master key as independent
credentials. The runtime facade authenticates to the private origin with its
own service account while preserving the job virtual key for LiteLLM. Its
allowlist contains text inference, embeddings, Anthropic messages, Responses,
and model discovery; management, UI, documentation, key, user, team, budget,
and spend routes are rejected before any upstream request. Since 2026-12-22 one more
route, LiteLLM's decisions route, is served after a saved key's name only
([ADR-0087](adr-0087-classification-through-the-gateway.md)).

This amendment is implemented and locally verified only. A protected plan,
apply, and live negative-route checks remain required before calling the live
estate isolated.

## Alternatives considered

- **Tunnel the laptop gateway** (ngrok, cloudflared). Zero infrastructure and
  it works today, which is why the lane map exists. Rejected as the durable
  answer: the URL changes on every restart, the gateway dies with the laptop
  lid, and 1200 concurrent VMs would funnel through a residential uplink.
- **LiteLLM on a spot VM with local Postgres.** Roughly $10 a month cheaper.
  Rejected because preemption drops every in-flight trial mid-run and there is
  no scale-out; a gateway is the one component every trial depends on.
- **Postgres inside the Cloud Run container.** Rejected: state is lost on every
  restart and each instance would hold its own keys.
- **No database, share the master key.** Rejected: it deletes per-run budgets
  and attribution, the point of ADR-0003.

## Consequences

- Every lane dials the public runtime facade. Only approved control-plane
  identities can reach the direct LiteLLM origin, where its master key remains
  a second authentication layer.
- Switching control planes strands the virtual keys minted on the old one.
  Drain running jobs first or list the old gateway under
  `GE_METER__LITELLM_RETIRED_GATEWAYS` until its routes close.
- Cost at idle is about $15 a month: one warm Cloud Run instance with CPU
  billed only during requests, plus the micro Cloud SQL instance. The
  checked-in configuration sets `cpu_idle = false` so LiteLLM's scheduled jobs
  get CPU between requests; it takes effect at the next manual `terraform
  apply`. From then the instance is billed for its whole life, about $58 a
  month before the free tier, plus the database (runbook section 5). Scale-out is
  Cloud Run's; the database is the ceiling and can be resized without a
  redeploy.
- A gcpbatch gateway run against an unroutable address now fails at submit or
  claim with the fix named, instead of consuming a VM and reporting a 0.

## Per-task source builds (GE-265)

Source-build admission changes `sandbox.py` image requirements for explicitly
opted-in task bundles. The Cloud Run gateway deployment, key store, and per-lane
reachability requirements in this decision remain in force. Build commands receive
the Docker client environment before execution credentials are passed to Harbor.

## Registry runtime follow-up attestation (232)

The `fee32776` sandbox change scoped the since-retired AWS lane's image-size lookup to
the accepted task version. Inspection confirms that gateway reachability checks, per-lane runtime
origins, virtual-key handling, and this Cloud Run/Cloud SQL decision are unchanged.
This is a source-level attestation; no gateway deployment or live call was made.

## Immutable source dependencies (GE-265B)

Cloud source images now require task-bound immutable dependency approvals.
This does not change gateway identity or credential custody; build-time network
isolation remains the separate GE-265A acceptance gate.
See [source image approval](../architectures/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.


## Isolated source-build networking (GE-265A)

Source builds now require an explicit build-network policy separate from runtime egress. Both BuildKit daemon fetches and nested RUN traffic are constrained before untrusted work starts; only the owned allowlisted proxy can leave the namespace. Gateway/model/judge credentials are not build inputs. See [source build networking](../architectures/source-build-network.md).

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or the local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. Local authentication behavior remains unchanged.

## Skill2Env integration (2026-10-01)

Skill2Env generation used only the owner-selected native Codex subscription credential, and validation used none. The worker dispatched this purpose through its configured creation runner without allocating a platform gateway route. The Cloud Run gateway decision and its virtual-key lifecycle were unchanged. Skill2Env was removed on 2026-11-21 (#2571).
