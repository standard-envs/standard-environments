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
timestamp: "2026-09-11T17:38:18Z"
status: stable
sources:
  - "infra/litellm/gcp/main.tf"
  - "infra/litellm/config.yaml"
  - "packages/ge-core/src/ge_core/config.py"
  - "packages/ge-core/src/ge_core/adapters/litellm_proxy.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - ".notes/tickets/functional/done/166-run-group-outcome-truth-and-drilldown.md"
verified:
  by: "controller"
  at: "2026-09-11T17:38:18Z"
  method: "PR345 round 1: docker submit refuses unresolved/ambiguous registry images, stages on_demand approved bases, single-job route freezes too; staging classifies timeouts/missing binary as LocalImageUnavailable and requires linux/amd64 (staging 15, local_runner 2, preflight 28, run_groups 135, worker regrade 1 tests green); then as before: Re-attested after the Docker lane learned to freeze and stage central-registry images; then as before: Reviewed shared Settings diff for AWS-only schema isolation; MeterSettings and gateway deployment decisions are unchanged. Focused config regressions passed. No deployment re-verification claimed. Prior evidence: Re-attested after merging main into 233c-2a; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP token refresh: 46 focused tests and the real Docker hostile token-realm regression passed; no live cloud claim. Previous evidence: GE-265A: 143 focused core tests and real Docker network/token-realm probes passed against the existing GE GOST 3.2.6 amd64 bootstrap; cloud acceptance remains pending. Previous evidence: GE-265B: 101 focused core tests, 54 API admission tests, 30 runner/manifest tests passed; real Docker approved-base, inherited-ONBUILD denial and local-registry tag-repoint proofs passed. No cloud deployment or network-isolation acceptance claimed. Previous evidence: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming main evidence: 232 follow-up reconciled with main 744608c4, preserving source protocol 3 and private token-channel contracts. 92 focused admission, Compose, source-build and token-channel tests passed with 11 Docker tests deselected; three mocked Terraform transitions passed. Verified retained execution-role permissions, distinct central role selection, exact pinned-reference inspection sizes and digest-matched alias fallback. Task schema/API/generated-job-config inspection disproves task.toml extra_docker_compose propagation; direct Harbor overlays retain runtime validation. No deployment or live cloud acceptance performed."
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

1. **One public gateway origin.** LiteLLM runs as a Cloud Run v2 service
   (`ge-litellm-<env>`) in the batch project. Both `GE_METER__LITELLM_BASE_URL`
   (control plane: key mint and revoke) and the runtime address agents dial are
   that one https origin, so the per-lane split disappears in production.
2. **Cloud SQL Postgres holds the keys.** Virtual keys, their budgets and spend,
   and the self-hosted models registered through the relay (ADR-0006) live in
   LiteLLM's own Postgres. Cloud Run instances are ephemeral and horizontally
   scaled, so the store must be outside the container: a `db-f1-micro`
   Postgres 16 instance on the Cloud SQL Enterprise edition, reached over the
   Cloud SQL connector socket. "Enterprise" is the ordinary edition; Enterprise
   Plus, the API default, refuses shared-core tiers and costs an order of
   magnitude more.
3. **Digest-pinned image, mirrored.** Cloud Run pulls only from Artifact
   Registry, so `ghcr.io/berriai/litellm-database:v1.97.0` is mirrored into the
   `ge` repository and referenced by its Artifact Registry digest. The same
   version pin as `infra/litellm/pyproject.toml`.
4. **Secrets in Secret Manager.** The master key is generated by Terraform and
   never leaves Secret Manager except into the operator's shell; the OpenRouter
   key, database URL and rendered `config.yaml` are secrets the service account
   can read and nothing else can.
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

## Auth/BYOK configuration amendment (2026-09-05)

The PR11 foundation adds `connector_enforcement = "REQUIRED"`,
`ssl_mode = "ENCRYPTED_ONLY"` and both Terraform and Cloud SQL API database
deletion protection. The existing Cloud Run connector socket and client IAM role
remain the connection path. The checked-in configuration still disables LiteLLM
backups and exposes one public HTTP origin for inference and administration.

This amendment records inspected configuration and passing local mock-provider
checks only. The historical live-apply verification above does not verify these
new settings. A protected live plan review, connector checks, management isolation,
approved recovery policy and isolated restore remain required before PR11 acceptance;
the [gateway runbook](../runbooks/platform-gateway-cloud-run.md#7-authbyok-hardening-and-recovery-gates)
records those gates. No infrastructure apply or key/salt rotation accompanied this
amendment.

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

- Every lane, including the laptop Docker lane, dials the same public origin.
  The gateway is reachable from the internet; authentication is LiteLLM's own
  master and virtual keys, so the master key must stay in Secret Manager and
  the operator's shell only.
- Switching control planes strands the virtual keys minted on the old one.
  Drain running jobs first or list the old gateway under
  `GE_METER__LITELLM_RETIRED_GATEWAYS` until its routes close.
- Cost at idle is about $15 a month: one warm Cloud Run instance with CPU
  billed only during requests, plus the micro Cloud SQL instance. Scale-out is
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

The `fee32776` sandbox change scopes AWS image-size lookup to the accepted task
version. Inspection confirms that gateway reachability checks, per-lane runtime
origins, virtual-key handling, and this Cloud Run/Cloud SQL decision are unchanged.
This is a source-level attestation; no gateway deployment or live call was made.

## Immutable source dependencies (GE-265B)

Cloud source images now require task-bound immutable dependency approvals.
This does not change gateway identity or credential custody; build-time network
isolation remains the separate GE-265A acceptance gate.
See [source image approval](../../docs/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.


## Isolated source-build networking (GE-265A)

Source builds now require an explicit build-network policy separate from runtime egress. Both BuildKit daemon fetches and nested RUN traffic are constrained before untrusted work starts; only the owned allowlisted proxy can leave the namespace. Gateway/model/judge credentials are not build inputs. See [source build networking](../../docs/source-build-network.md).

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or AWS/local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. AWS and local authentication behavior remains unchanged.
