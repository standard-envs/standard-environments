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
timestamp: "2026-10-02T06:00:00Z"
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
  by: "claude/cli-model-lists"
  at: "2026-10-02T06:00:00Z"
  method: "Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no gateway runbook step here moved; read against the diff."
  details: "Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Attestation only (parity lane C, 2026-09-30): config.py gained only the derived Settings.cli_home_root property; re-read the gateway settings this runbook sets, unchanged. Earlier: Invite friends (2026-09-25): re-read section 2 against config.py and infra/hosted-vm/env.example. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions layer 2 (2026-09-23): config.py gained two top-level Settings fields, harness_versions_enabled (default off) and harness_version_window (default 20), for the harness version picker; re-read the settings this note documents, none of them changed. Earlier: 420 revert: the runbook describes the restored six-hourly Cloud Scheduler trigger again, with no worker key and no manual-run guard. Earlier: re-reviewed, nothing this note documents changed. Earlier: Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR357 source review: deployment steps were reconciled with the inference-only runtime facade and IAM-only management cutover. Live apply remains pending."
  status: pass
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

The main VM takes the same `GE_METER__*` values in its `control-plane.env` ([main VM](main-vm.md)); there only the owner launches platform-funded runs.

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
Name that file in `GE_METER__LITELLM_IDENTITY_CREDENTIALS_FILE`; the API, worker
and CLI mint the token from it and ambient ADC stays the operator's user
credentials for storage. Do not set `GOOGLE_APPLICATION_CREDENTIALS` to it: the
worker's CAS bucket check then runs as the gateway account and fails (2026-09-15).
Additional deployed service accounts may instead be listed in
`management_invoker_members`.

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
