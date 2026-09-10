---
type: architecture
title: "Platform Gateway Architecture"
description: "How the budgeted LiteLLM gateway is reached from every execution lane: control-plane and runtime addresses, the per-lane address registry, the reachability refusals at submit and claim, and the Cloud Run deployment that gives all lanes one public origin."
resource: "packages/ge-core/src/ge_core/config.py"
tags:
  - architecture
  - litellm
  - model-gateway
  - gcp-batch
  - cloud-run
  - metering
  - lanes
timestamp: "2026-09-10T13:47:30Z"
status: stable
sources:
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "packages/ge-core/src/ge_core/adapters/litellm_proxy.py"
  - resource: "packages/ge-core/src/ge_core/adapters/litellm_route_lifecycle.py"
  - resource: "services/worker/src/ge_worker/service.py"
  - resource: "services/api/src/ge_api/services/sandbox.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/manifest.py"
  - resource: "infra/litellm/gcp/main.tf"
verified:
  by: "controller"
  at: "2026-09-10T13:47:30Z"
  method: "Reviewed shared Settings diff for AWS-only schema isolation; gateway address selection and MeterSettings validation are unchanged. Focused config regressions passed. No gateway deployment acceptance claimed. Prior evidence: Re-attested after merging main into 233c-2a; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP registry refresh evidence: 46 focused tests and one real Docker hostile token-realm fixture passed; no cloud acceptance claimed. GE-265A prior evidence: 143 focused core tests and 14 real Docker fixtures cover network and token-realm isolation; cloud acceptance remains pending. GE-265B integration with main PR289: 151 focused API admission/readiness/CLI tests and 71 AWS lifecycle/provenance/GCP runner tests passed. Source approvals use explicit central digests or same-digest mirrors without catalog alias selection; foreign and stale AWS targets refuse before allocation. Shared task-bound central registry flow and protocol-1 compatibility are preserved. No cloud deployment or live acceptance claimed. Prior evidence: 233a: main merged after PR 291 (frozen gateway channel); ensure_ready checks every enabled region's runner image once per digest and feeds those labels to provenance without a second read; then as before: 233b: governed dependency re-attested after the frozen-channel concepts were refreshed; no content change to this concept; then as before: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming main evidence: 232 follow-up reconciled with main 744608c4, preserving source protocol 3 and private token-channel contracts. 92 focused admission, Compose, source-build and token-channel tests passed with 11 Docker tests deselected; three mocked Terraform transitions passed. Verified retained execution-role permissions, distinct central role selection, exact pinned-reference inspection sizes and digest-matched alias fallback. Task schema/API/generated-job-config inspection disproves task.toml extra_docker_compose propagation; direct Harbor overlays retain runtime validation. No deployment or live cloud acceptance performed."
  status: pass
stale_after: "2027-09-03"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/runbooks/platform-gateway-cloud-run.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
  - "okf/adrs/adr-0007-platform-gateway-on-cloud-run.md"
implements:
  - "okf/adrs/adr-0007-platform-gateway-on-cloud-run.md"
covers:
  - "packages/ge-core/src/ge_core/ports/model_gateway.py"
  - "packages/ge-core/src/ge_core/ports/gateway_route.py"
  - "packages/ge-core/src/ge_core/ports/meter.py"
  - "packages/ge-core/src/ge_core/adapters/litellm*.py"
  - "packages/ge-core/src/ge_core/adapters/model_catalogs.py"
  - "packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py"
  - "packages/ge-core/src/ge_core/models/model_*.py"
  - "infra/litellm/gcp/**"
---

# Platform Gateway Architecture

The platform gateway is a LiteLLM proxy that turns one upstream provider
credential (OpenRouter today, self-hosted servers through the relay) into one
budgeted virtual key per job. This document is about the addresses: who dials
the gateway, from where, and what happens when a lane cannot.

## Two addresses, one gateway

| Address | Who dials it | Setting |
| --- | --- | --- |
| Control plane | API (harness admission, endpoint registration) and worker (mint, read, revoke keys) | `GE_METER__LITELLM_BASE_URL` + `GE_METER__LITELLM_MASTER_KEY` |
| Runtime | The agent and judge processes inside the sandbox | `GE_METER__LITELLM_RUNTIME_BASE_URL`, per lane `GE_METER__LITELLM_RUNTIME_BASE_URLS` |

Both are validated as bare http(s) origins (`validated_runtime_base_url`).
With the Cloud Run gateway the two are the same public origin and the runtime
settings stay unset. They differ only when the gateway is local: the laptop
reaches it at `127.0.0.1:4000`, a Docker Desktop container at
`host.docker.internal:4000`, and a GCP Batch VM not at all.

## The runtime address flows to the sandbox

```
MeterSettings.runtime_base_url_for(lane)        # registry lookup, default shared
  -> LiteLlmProxyClient.runtime(key)            # GatewayRuntime(key, base_url)
  -> JobService._gateway_runtime(job)           # swaps base_url to the lane's row
  -> JobSpec.gateway_runtime
     docker lane:   local_runner writes OPENAI_BASE_URL / ANTHROPIC_BASE_URL
     gcpbatch lane: SecretPayload.gateway_runtime -> Secret Manager -> VM runner
                    -> local_runner on the VM, same env contract
```

The VM runner rebuilds a docker-lane `JobSpec` from the payload, so the address
is used verbatim inside the VM. There is no translation step on the VM, which
is why the worker has to hand it a routable origin.

## The lane registry

`MeterSettings.litellm_runtime_base_urls` is a `dict[lane -> origin]`; a lane
without a row falls back to `litellm_runtime_base_url`. Environment form:

```
GE_METER__LITELLM_RUNTIME_BASE_URLS='{"gcpbatch":"https://<public-origin>"}'
```

One row per lane rather than a branch per lane (principal intuition 9). It
exists for the development topology, a laptop gateway plus a tunnel for the
gcpbatch lane, and is unnecessary once every lane dials the Cloud Run origin.

## Reachability refusals

`MeterSettings.cloud_unreachable_host(lane)` returns the gateway host a cloud VM
on that lane could never dial, or `None`:

- `host.docker.internal`, `localhost`, any `*.localhost`
- loopback, link-local and unspecified IP literals (`127.0.0.1`, `::1`,
  `0.0.0.0`, `169.254.x`)
- everything else passes, including RFC 1918 addresses, because a gateway
  inside `ge-batch-vpc` is a valid shape

It is checked twice, and both refusals name the env key that fixes them:

| Where | Trigger | Outcome |
| --- | --- | --- |
| Submit (`resolve_sandbox`, `resolve_run_group_sandboxes`, `gateway="litellm"`) | gcpbatch selection with an unreachable host | `JobSubmissionRefused("gcpbatch refused at submit: gateway address … is not reachable from GCP Batch VMs; set GE_METER__LITELLM_RUNTIME_BASE_URLS for gcpbatch")` |
| Claim (`JobService._gateway_runtime`, any non-docker lane) | same, before a key is minted | `GatewayUnreachableFromLane` → `fail_unstarted_launch(failure_reason="environment_configuration", failure_retryable=False)` |

The claim-time check exists because retries clone the source job's environment
and gateway route without passing through submit.

## Deployment (ADR-0007)

```
                     +-------------------------------+
  laptop API/worker  |  Cloud Run  ge-litellm-<env>  |   Cloud SQL Postgres 16
  ------------------>|  litellm-database v1.97.0     |-->  keys, budgets, spend,
  docker containers  |  min 1 instance, 2 GiB        |   registered models
  ------------------>|  /config/config.yaml (secret)  |
  GCP Batch VMs      |  LITELLM_MASTER_KEY, DATABASE_URL, OPENROUTER_API_KEY
  (Cloud NAT egress) |    from Secret Manager         |
  ------------------>+-------------------------------+
```

Terraform root: `infra/litellm/gcp`, state prefix `litellm` in the shared
`<project>-tfstate` bucket. The service account can read exactly the four
secrets and connect to the one instance. Ingress is public; authorization is
LiteLLM's key check. Sizing facts from the first apply: the container needs more
than 1 GiB at startup (Prisma client generation), the Cloud SQL API defaults to
the Enterprise Plus edition which rejects `db-f1-micro`, and Cloud Run resolves
image digests against Artifact Registry, not the digest Docker reports locally
after a cross-registry push.

## Catalog search and single-provider reads (ticket 169)

`ge_core.adapters.model_catalogs` carries the retained-snapshot search that
backs the bounded OpenRouter roster: `rank_and_filter_models` filters a
pre-sorted `CatalogModel` sequence by an optional free-only flag and query,
then ranks matches 0 exact, 1 prefix, 2 substring over both the provider
model id and the display name, breaking ties by id. It never calls a
provider; it operates on whatever snapshot the caller already fetched, so
paging through search results costs no extra upstream I/O.

`single_provider_catalog` (`services/api/src/ge_api/services/model_catalogs.py`)
is `surface_catalogs`'s single-provider sibling: it binds one caller's
runnable credential for one provider, fetches that provider's catalog alone,
and re-checks credential health after the fetch the same way `surface_catalogs`
does, so a credential revoked mid-fetch still comes back `CREDENTIAL_UNUSABLE`
rather than serving models against a dead key. It exists because the roster
route now serves a searchable, paged OpenRouter catalog on demand instead of
embedding the full snapshot in the roster response.

## Evidence status — 2026-09-05

The address and virtual-key contracts above describe implementation. The Cloud Run
section records prior deployment observations; this OKF reconciliation did not
contact that service or mint a key. Harness eligibility still depends on the
[registry and retained proof](harbor-harness-matrix.md). Job/trial/phase usage
attribution limitations remain documented in [outcomes](run-outcome-classification.md)
and private Ticket 177.

## Per-task source builds (GE-265)

`PhaseManifest.source_build_protocol = 3` participates in the runner compatibility
hash; deploy rebuilt agent and grader runner images with source-build admission.
Task Dockerfiles build before agent/judge execution. Build subprocesses receive only
the frozen Docker client environment, not model or judge environment credentials.
Gateway routing and virtual-key allocation continue through the existing phase flow.

## Registry runtime follow-up boundary (232)

AWS task-bound image sizing and managed-bridge validation do not alter gateway
host validation, frozen runtime origins, or virtual-key allocation and revocation.
Task-authored Compose network overrides now refuse before direct Harbor startup,
including for source-build tasks. This validates Compose configuration; it does
not establish BuildKit metadata isolation or a new gateway deployment.

## Immutable source dependencies (GE-265B)

Source protocol version 3 participates in the compatibility hash. Task-image
approvals are non-secret manifest data, validated before image staging; gateway
credentials remain outside dependency evidence.
See [source image approval](../../docs/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

Protocol 3 is the default for new phase manifests; readers also accept protocols 1 and 2 for shared-image jobs already in flight. This preserves the frozen protocol when workers attach agent output instead of breaking durable grader transitions.


## Isolated source-build networking (GE-265A)

Source-build protocol 3 adds mandatory build-network enforcement to the immutable dependency contract. The compatibility hash refuses older runners. Runtime gateway authorization remains separate: build permissions admit exact public HTTP/HTTPS destinations through the owned proxy, never model or judge credentials.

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
