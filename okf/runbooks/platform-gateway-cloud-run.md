---
type: runbook
title: "Runbook: Platform Gateway on Cloud Run"
description: "Deploy, point stacks at, verify, size, rotate and tear down the Cloud Run LiteLLM gateway and its Cloud SQL key store, including the three apply failures met on the first deploy and the interim tunnel topology for a laptop gateway."
resource: "infra/litellm/gcp/main.tf"
tags:
  - runbook
  - litellm
  - cloud-run
  - cloud-sql
  - model-gateway
  - gcp-batch
  - terraform
timestamp: "2026-09-13T20:05:00Z"
status: stable
sources:
  - "infra/litellm/gcp/main.tf"
  - "infra/litellm/gcp/README.md"
  - "infra/litellm/config.yaml"
  - "infra/litellm/sync_cheaperinference.py"
  - "infra/litellm/gcp/tests/security.tftest.hcl"
  - "infra/control-plane/modules/cloud-sql/main.tf"
  - "packages/ge-core/src/ge_core/config.py"
verified:
  - by: "controller"
    at: "2026-09-13T16:10:00Z"
    method: "PR357 source review reconciled deployment steps with the inference-only runtime facade and IAM-only management cutover."
    status: pass
  - by: "controller"
    at: "2026-09-13T20:05:00Z"
    method: "Terraform contract tests and a read-only live-state plan verify the staged edge procedure without applying it."
    status: warning
    details: "DNS, certificate, Cloud Armor, protected inference, and final direct-origin rejection checks are intentionally pending."
related:
  - "okf/architectures/platform-gateway.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
  - "okf/runbooks/relay-operations.md"
depends_on:
  - "okf/adrs/adr-0007-platform-gateway-on-cloud-run.md"
---

# Runbook: Platform Gateway on Cloud Run

The platform LiteLLM gateway lives in `infra/litellm/gcp`: an IAM-only Cloud Run
management service `ge-litellm-<env>`, a public inference-only facade
`ge-litellm-<env>-runtime`, a Cloud SQL Postgres 16 instance
`ge-litellm-<env>-pg`, five Secret Manager secrets, and a scheduled catalog
sync Cloud Run Job with separate execution and invocation identities.
Background and alternatives: ADR-0007. First deployed 2026-09-03 to
`general-envs-poc-20260824`, region `us-east1`.

## 1. Deploy or update

```bash
REPO_ROOT=$(git rev-parse --show-toplevel)
export TF_VAR_openrouter_api_key="$OPENROUTER_API_KEY"     # from ~/.env, never a tfvars file
set -a; source "$REPO_ROOT/.env"; set +a
export TF_VAR_cheaperinference_api_key="$CI_API_KEY"
export TF_VAR_runtime_proxy_image="us-east1-docker.pkg.dev/<project>/ge/gateway-runtime@sha256:<digest>"
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" init -backend-config=bucket=<project>-tfstate
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" plan
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" apply
```

### Runtime edge: stage before cutover

The runtime edge is opt-in and has a separate cutover switch. Provisioning it
does not change `runtime_gateway_url`, Cloud Run ingress, or any running job:

```bash
export TF_VAR_runtime_edge_domain="runtime.example.com"
unset TF_VAR_runtime_edge_cutover_enabled
unset TF_VAR_runtime_edge_ingress_restricted
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" plan
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" apply
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" output -raw runtime_edge_ip
```

Create a DNS `A` record from that hostname to `runtime_edge_ip`. Wait until
`gcloud compute ssl-certificates list --filter="managed.domains=runtime.example.com"`
reports an `ACTIVE` managed certificate. Use `runtime_edge_url` to prove `/healthz`
returns 200, `/model/info` remains rejected by the facade, and one budget-limited
inference call succeeds. The HTTPS proxy requires TLS 1.2 or newer with the
modern SSL profile. Cloud Armor uses a per-source-IP abuse ceiling rather than
trusting caller-supplied credential headers. A source receives 429 above 6,000
requests per minute and is banned above 12,000 requests per minute for five
minutes. Those defaults leave the current 16-job remote-worker ceiling room for
375 requests per minute per job even when the whole regional fleet shares one
Cloud NAT address. Tune both threshold variables from observed traffic before
raising remote concurrency; LiteLLM remains the per-job spend and model-scope
control. Load-balancer request logging samples 10% by default; temporarily set
`TF_VAR_runtime_edge_log_sample_rate=1` for a bounded diagnostic window.

After those checks pass, move the runtime output without restricting the direct
origin:

```bash
export TF_VAR_runtime_edge_cutover_enabled=true
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" plan
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" apply
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" output -raw runtime_gateway_url
```

Restart every API and worker process from that protected output and prove a new
budget-limited job uses it. Existing jobs can still use the direct `run.app`
origin during this phase. Before closing that origin, cordon every
launch-producing API route at the deployment ingress: `POST /jobs`,
`POST /jobs/*/retry-agent`, `POST /run-groups`, and
`POST /run-groups/*/retry` must return a maintenance response while reads,
cancellation, and worker callbacks remain available. Keep the cordon active
through the final apply and proof. Do not restrict ingress if the deployment
cannot enforce this route-specific cordon.

Only after the cordon is proved, every caller uses the protected output, and
`job_submissions` has no non-terminal rows holding the direct origin:

```bash
export TF_VAR_runtime_edge_ingress_restricted=true
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" plan
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" apply
```

Cloud Run ingress is now `internal-and-cloud-load-balancing`; direct internet
requests to `run.app` no longer reach the facade. Prove the protected origin and
the direct-origin rejection, then remove the launch-route cordon. To roll back,
restore the cordon, unset `TF_VAR_runtime_edge_ingress_restricted`, apply and
prove the direct origin, then unset `TF_VAR_runtime_edge_cutover_enabled`, apply,
restart callers from the direct output, and only then reopen submissions or
remove edge resources.

Treat `runtime_edge_domain` as immutable while caller cutover is enabled. To
change hostnames, first complete the rollback above so the direct origin is
active, then change the domain, apply, publish the new DNS record, and wait for
the replacement certificate to become `ACTIVE` before repeating cutover. Never
point active callers at a newly replaced certificate that is still provisioning.

Management isolation is a two-stage cutover. First plan/apply with
`TF_VAR_legacy_public_management_enabled=true` to create and verify the runtime
facade without removing the old invocation grant. Point and restart the API and
workers using section 2, prove mint/infer/usage/revoke, then unset that variable
and review the final plan that removes the management `allUsers` member. Never
leave the legacy switch enabled after the final negative-route checks.

> The provider keys reach Terraform as variables and are written into
> `google_secret_manager_secret_version` resource, so it is persisted in the
> plan and the state that lands in the `<project>-tfstate` bucket and its
> version history. Anyone who can read that state can read the key. Keep the
> state bucket locked down (uniform access, no public reads, restricted IAM),
> treat a leaked state as a key rotation, and prefer injecting the secret
> version out of band once the estate is past POC.

Cloud Scheduler refreshes CheaperInference's exact model rows at minute 17
every six hours. This provides four normal attempts before the platform marks a
registration stale at 24 hours. The Cloud Run task retries once; Scheduler's
three retries cover only a failed request to start an execution, not a task that
fails after the Jobs API accepts it. A failed task recovers at the next
six-hour run unless an operator intervenes. Trigger and inspect the job with:

```bash
JOB=$(terraform -chdir="$REPO_ROOT/infra/litellm/gcp" output -raw catalog_sync_job)
gcloud run jobs execute "$JOB" --region us-east1 --wait
gcloud run jobs executions list --job "$JOB" --region us-east1 --limit 5
gcloud scheduler jobs describe "$JOB" --location us-east1 \
  --format='yaml(state,schedule,timeZone,lastAttemptTime,status)'
```

Successful execution logs contain a JSON result with the current provider model
count, never either credential. Re-running is idempotent. The sync retires only
stale rows carrying the CheaperInference provider tag; it does not touch
OpenRouter or self-hosted registrations. An empty usable provider catalog fails
before any gateway writes, preserving the last known roster. Alerting on repeated scheduler or job
failures remains an operational follow-up; use the execution list during the
POC.

A fresh apply takes about 12 minutes; Cloud SQL is 10 of them. Three failures
met on the first deploy, each with its fix already in `main.tf`:

| Symptom | Cause | Fix in place |
| --- | --- | --- |
| `Invalid Tier (db-f1-micro) for (ENTERPRISE_PLUS) Edition` | The API defaults new instances to Enterprise Plus, which has no shared-core tiers | `edition = "ENTERPRISE"` (the ordinary edition, about $9/month) |
| `Image '…@sha256:…' not found` | `docker push` to Artifact Registry stores a different manifest digest than the ghcr.io one Docker shows locally | `litellm_image` is the digest from `gcloud artifacts docker images describe` |
| `The user-provided container ran out of memory` | LiteLLM plus Prisma generation needs more than 1 GiB at startup | `memory = "2Gi"` |

Mirroring a new LiteLLM version:

```bash
V=1.97.0
docker pull --platform linux/amd64 ghcr.io/berriai/litellm-database:v$V
docker tag ghcr.io/berriai/litellm-database:v$V us-east1-docker.pkg.dev/<project>/ge/litellm-database:v$V
docker push us-east1-docker.pkg.dev/<project>/ge/litellm-database:v$V
gcloud artifacts docker images describe us-east1-docker.pkg.dev/<project>/ge/litellm-database:v$V \
  --format="value(image_summary.digest)"                   # this digest goes in variables.tf
```

Keep the version equal to `infra/litellm/pyproject.toml`; the two must stay one
pin. Only tags of the form `v<ver>` exist on ghcr.io for `litellm-database`
(`main-v<ver>` does not).

## 2. Point a stack at it

Every API and worker process needs the management origin, its audience, the
master key, and the separate public runtime origin:

```bash
export GE_METER__LITELLM_BASE_URL=$(terraform -chdir=infra/litellm/gcp output -raw gateway_url)
export GE_METER__LITELLM_MASTER_KEY=$(gcloud secrets versions access latest \
  --secret=$(terraform -chdir=infra/litellm/gcp output -raw master_key_secret))
export GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE="$GE_METER__LITELLM_BASE_URL"
export GE_METER__LITELLM_RUNTIME_BASE_URL=$(terraform -chdir=infra/litellm/gcp output -raw runtime_gateway_url)
unset GE_METER__LITELLM_RUNTIME_BASE_URLS
```

The process should run as the `management_client_service_account` output.
Members explicitly listed in `control_plane_impersonator_members` may create a
local ADC file with
`gcloud auth application-default login --impersonate-service-account=<management-client-sa>`.
Set `GOOGLE_APPLICATION_CREDENTIALS` to that file. Additional deployed service
accounts may instead be listed in `management_invoker_members`.

Restart only when `job_submissions` has no non-terminal rows: virtual keys are
minted on the control plane a job started on, and a key minted on the laptop
gateway is unknown to the Cloud Run one. To keep old routes closable during a
switch, set `GE_METER__LITELLM_RETIRED_GATEWAYS` to a JSON list of objects,
each with the previous `base_url`, its `master_key`, and the optional
`identity_token_audience` when that service is IAM-private. Include its public
`runtime_base_url` when management and runtime use separate origins, for example
`[{"base_url":"https://old-admin.example","runtime_base_url":"https://old-runtime.example","master_key":"<old-master-key>","identity_token_audience":"https://old-admin.example"}]`.
Keep the old master key available until every old route releases.

Never echo the master key into a log or a transcript, and do not read it from
another process with `ps eww` (its environment is visible in the output and
any recording of it); fetch it from Secret Manager in the launching shell.

## 3. Verify

```bash
set -o pipefail
URL=$(terraform -chdir=infra/litellm/gcp output -raw gateway_url)
RUNTIME=$(terraform -chdir=infra/litellm/gcp output -raw runtime_gateway_url)
IDENTITY=$(gcloud auth print-identity-token --audiences="$URL")
curl -s -o /dev/null -w '%{http_code}\n' "$URL/model/info"            # 403: direct unauthenticated origin is private
curl -s -H "X-Serverless-Authorization: Bearer $IDENTITY" \
  -H "Authorization: Bearer $GE_METER__LITELLM_MASTER_KEY" "$URL/model/info" \
  | jq '[.data[] | select(.model_name | startswith("cheaperinference/"))] | length'
curl -s -o /dev/null -w '%{http_code}\n' "$RUNTIME/model/info"        # 404: facade rejects management
```

Then launch one gateway-routed run on each lane. On `gcpbatch` the trial's
agent phase must show non-zero usage counters; a `failed` attempt with
`agent_no_model_calls` means the VM still could not reach the gateway (check
the address in the job's Secret Manager payload, and that the worker was
restarted with the new env).

### CheaperInference rollout evidence — 2026-09-10

Revision `ge-litellm-poc-00002-wkd` served 100% of traffic with
`CI_API_KEY` bound to Secret Manager. `/health/readiness` reported `healthy`
and `db=connected`; `/model/info` returned 60 `cheaperinference/*` rows and no
exposed API-key values. A `gpt-4.1-nano` canary returned `OK` with 11 prompt
and 2 completion tokens. Upstream request
`beac0407-ff60-4b0f-9a9a-60690cc52ddd` settled at $0.000001; LiteLLM request
`gen_01M26P5ECBRR7N3A4KE13VJX7V` recorded the conservative $0.000001615
estimate. This proves the gateway path, not a Harbor task or Batch lane.

The catalog scheduler was applied from an inspected `8 add, 0 change, 0
destroy` targeted plan. Direct execution `ge-litellm-poc-catalog-sync-mdnwl`
completed in 40.45 seconds. Scheduler-triggered execution
`ge-litellm-poc-catalog-sync-qvt6z` then completed in 32.56 seconds and logged
`provider_models=60`, `upserted=60`, `retired=0`. The schedule reported
`ENABLED`, `17 */6 * * *`, UTC, with its OAuth service account and empty status.
Security-hardened image digest `sha256:ffead06c…ff2fb` was then deployed in place;
execution `ge-litellm-poc-catalog-sync-dfwwb` completed successfully and logged
the same 60 upserts with zero retirements.

## 4. Interim: laptop gateway plus tunnel

Until the Cloud Run gateway exists in a project, the gcpbatch lane can be given
a tunnel to the laptop gateway. Cheap, but the URL changes on every tunnel
restart and the gateway dies with the laptop:

```bash
ngrok http 4000                                  # note the https URL from http://127.0.0.1:4040/api/tunnels
export GE_METER__LITELLM_RUNTIME_BASE_URLS='{"gcpbatch":"https://<tunnel-host>"}'
```

Restart the worker (it hands the address to VMs) and the API (it refuses at
submit without a row). With no row and a Docker-only address the platform
refuses gcpbatch gateway runs at submit and at claim, naming this env key.

## 5. Size and cost

Idle: one warm instance with CPU billed only while serving, plus `db-f1-micro`,
about $15 a month. Raise `max_instances` for large benchmarks; the database is
the ceiling and can be resized in place (`sql_tier`). Cloud SQL's smallest
instance takes roughly 25 connections per LiteLLM instance; watch
`cloudsql.googleapis.com/database/postgresql/num_backends` when scaling past a
handful of instances.

## 6. Rotate or tear down

- Rotate the master key: `terraform taint random_password.master_key`,
  `terraform apply`, then repeat section 2 on every stack. All existing virtual
  keys survive; only the master changes.
- Rotate the OpenRouter key: change `TF_VAR_openrouter_api_key` and apply. Both
  the master key and the OpenRouter key are resolved only when an instance
  starts, so a warm revision keeps serving the old secret: force a new revision
  and drain the old one (`gcloud run services update <svc> --region <r>
  --update-labels rotate=$(date +%s)`, or redeploy) and verify section 3
  against the new revision before you update stacks to the new master key.
  Until the new revision is live, mint/read/revoke on the new key fails and the
  revoked OpenRouter key can still be used.
- Rotate the CheaperInference key: change `TF_VAR_cheaperinference_api_key`,
  apply, force a new Cloud Run revision as above, rerun the catalog sync, and
  complete one bounded canary before revoking the previous key.
- Tear down: the proposed configuration enables Terraform and Cloud SQL API
  deletion protection. An intentional teardown needs a reviewed change disabling
  both protections first. Backups remain disabled; protection is not recovery.


## 7. Auth/BYOK hardening and recovery gates

**2026-09-05 local configuration evidence only:** this PR11 foundation proposes
connector enforcement, encrypted-only transport and both deletion protections for
LiteLLM's database. No infrastructure plan against live state, apply, IAM probe,
secret inspection or restore was performed. The earlier live deployment evidence
above describes the POC deployment, not these new controls. PR04 and the remaining
PR11 acceptance criteria are still release dependencies.

Cloud Run already mounts this database through `/cloudsql` and its service account
has `roles/cloudsql.client`; enforcing connectors preserves that configured path.
The public database IP remains enabled without authorized networks. This does not
make the gateway HTTP service private. The provider documents the controls in
[Cloud SQL instance settings](https://registry.terraform.io/providers/hashicorp/google/7.33.0/docs/resources/sql_database_instance).

| Surface | Checked-in configuration | Evidence still required before production |
| --- | --- | --- |
| GE database | Separate instance; backups and PITR enabled; seven retained backups and seven days of transaction logs; dual deletion protection; connector enforcement; runtime and migrator IAM accounts | Live backup success, effective database grants, impersonation policy and isolated restore rehearsal |
| LiteLLM database | Connector mount and client IAM; proposed enforced connector/encrypted transport and dual deletion protection; backups still disabled | Approved backup/PITR retention and cost, live connector verification, separate recovery exercise |
| Gateway HTTP administration | LiteLLM origin has named IAM invokers; a secretless public facade allowlists runtime inference routes | Protected plan, live negative management tests, direct-origin bypass denial, and a budgeted inference canary |
| Gateway database role | One password-based `litellm` database user; startup image owns migration behavior | Inspect pinned image's runtime/migration requirements, then split and verify actual SQL privileges without breaking startup |
| Encryption and secret recovery | Master key, database URL, platform upstream key and config are in Secret Manager; secret versions also occur in Terraform state | Determine actual stored-record encryption and required key/salt versions, designate operator access, prove decryption after isolated restore |

Do not rotate or introduce `LITELLM_SALT_KEY` as a configuration cleanup. First
inventory the pinned LiteLLM version's encryption behavior and deployed key sources
without recording secret values. A replacement key can make existing encrypted
records unreadable. `bootstrap.py` only generates the Prisma client; it does not
establish database privileges or prove recovery of encrypted records.

### Safe verification before applying

Run the local schema and mock-provider plan checks, which do not contact the cloud:

```bash
terraform -chdir=infra/litellm/gcp init -backend=false -input=false -lockfile=readonly
terraform -chdir=infra/litellm/gcp fmt -check -recursive
terraform -chdir=infra/litellm/gcp validate
terraform -chdir=infra/litellm/gcp test
```

Local results (2026-09-13): pinned Google 7.33.0 and random 3.7.2 providers
initialized without a backend; formatting and validation passed; three
mock-provider contracts passed. They check the public/private IAM split, the
facade's absence of secrets and database mounts, catalog-sync identity, both
deletion protections, required connectors, encrypted transport, and the existing
Cloud Run socket mount/client permission.

At deployment review, inspect a protected live plan for only the intended instance
settings and no replacement. Confirm Cloud Run's connection path and any operator
clients use supported Cloud SQL connectors, then schedule any connection disruption.
After apply, verify the gateway can read/write a synthetic record through its
connector and that direct unencrypted/non-connector access is denied. Keep outputs
free of database URLs, keys and secret values. Local tests cannot prove these live
properties.

### Recovery rehearsal requirements

1. Agree retention, recovery objectives, incident owner and backup costs separately
   for GE and LiteLLM. GE's existing retention is a configuration fact, not an agreed
   product RPO/RTO. LiteLLM has no configured recovery guarantee today.
2. Inventory recoverable secret version identifiers and encryption dependencies
   outside database backups. Restrict Terraform state and backup access; a database
   backup alone does not restore keys, secret versions or authorization state.
3. Restore each database into an isolated destination with no production routes,
   workers or upstream access. Retain original databases and key versions. Verify
   expected records and decryption using synthetic fixtures; measure actual recovery
   time and data loss without printing recovered credentials.
4. Reconcile revocations, disabled users, cancelled runs and expired grants against
   current authority before any restored service accepts traffic (PR14/16). Prove an
   older backup cannot reactivate a revoked credential or resume a cancelled job.
5. Record the restore point, software version, secret version identifiers, negative
   authorization results and operator sign-off. Until then, restored data remains
   isolated and PR11's restore acceptance is unverified.
