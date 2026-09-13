# LiteLLM gateway on Cloud Run

The platform gateway as a private management origin plus a public,
inference-only origin that every lane can dial. Before this root existed the only
gateway ran on a laptop at `host.docker.internal:4000`, which a Batch VM
cannot resolve, so every gateway-routed gcpbatch trial made zero model calls
(ticket 166).

What it creates, all in the batch project:

- Cloud Run v2 service `ge-litellm-<env>` running the digest-pinned
  `litellm-database` image mirrored into the `ge` Artifact Registry repo,
  `--config /config/config.yaml` from `../config.yaml`, min 1 instance so the
  worker's 10 s control-plane calls never hit a cold start.
- Cloud Run v2 service `ge-litellm-<env>-runtime` with no secrets or database
  access. It forwards only the reviewed inference route allowlist to LiteLLM.
- Cloud SQL Postgres 16 (`db-f1-micro`, 10 GB) for LiteLLM's keys, budgets and
  registered models, reached over the Cloud SQL connector socket.
- Secret Manager secrets for the master key (generated), database URL,
  OpenRouter key and the rendered config; a service account that can read
  exactly those and connect to the instance.
- A digest-pinned Cloud Run Job that refreshes CheaperInference registrations
  every six hours through Cloud Scheduler. Its identity can read only the
  LiteLLM master key and CheaperInference key.

The management service requires Cloud Run IAM plus the LiteLLM master key.
Only the runtime facade is public; job virtual keys still enforce model scope
and budget inside LiteLLM.

An optional global external HTTPS load balancer can protect that facade with
Cloud Armor before direct Cloud Run ingress is restricted. Edge provisioning,
caller cutover, and direct-origin closure are independent, so existing jobs can
drain on the URL they were given.

## Apply

```bash
export TF_VAR_openrouter_api_key="$OPENROUTER_API_KEY"
export TF_VAR_cheaperinference_api_key="$CI_API_KEY"
export TF_VAR_runtime_proxy_image="us-east1-docker.pkg.dev/<project>/ge/gateway-runtime@sha256:<digest>"
cd infra/litellm/gcp
terraform init -backend-config=bucket=<project>-tfstate
terraform apply
```

Set `runtime_edge_domain` to provision the protected edge without changing the
active runtime output. DNS, certificate proof, caller cutover, direct-ingress
restriction, and rollback use the two switches documented in the
[platform gateway runbook](../../../okf/runbooks/platform-gateway-cloud-run.md#runtime-edge-stage-before-cutover).

For the live cutover, first apply with
`TF_VAR_legacy_public_management_enabled=true`, update the API and workers to
use the new management IAM audience and runtime output, then apply again with
the switch unset. The secure steady state is `false`; it removes `allUsers`
from the LiteLLM service after callers have moved.

`catalog_sync_image` must point at the immutable Artifact Registry digest built
from this checkout. The build script uses the same exact-pinned dependencies as
the runner images but selects the catalog-only entrypoint:

```bash
uv run python scripts/build_batch_runner_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge \
  --repository catalog-sync --image-version <commit> --provider catalogsync
```

Build the runtime facade from its small package and reviewed lockfile:

```bash
uv run python scripts/build_gateway_runtime_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge
```

The scheduled sync is idempotent and retires only stale rows marked
`ge_platform_provider=cheaperinference`. To run it immediately:

```bash
gcloud run jobs execute ge-litellm-<env>-catalog-sync --region <region> --wait
```

Mirror a new LiteLLM version before changing `litellm_image`:

```bash
docker pull --platform linux/amd64 ghcr.io/berriai/litellm-database:v<ver>
docker tag ghcr.io/berriai/litellm-database:v<ver> us-east1-docker.pkg.dev/<project>/ge/litellm-database:v<ver>
docker push us-east1-docker.pkg.dev/<project>/ge/litellm-database:v<ver>
gcloud artifacts docker images describe us-east1-docker.pkg.dev/<project>/ge/litellm-database:v<ver> --format="value(image_summary.digest)"  # the AR digest, not the local one
```

## Point the platform at it

```bash
GE_METER__LITELLM_BASE_URL=$(terraform output -raw gateway_url)
GE_METER__LITELLM_MASTER_KEY=$(gcloud secrets versions access latest --secret=$(terraform output -raw master_key_secret))
GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE="$GE_METER__LITELLM_BASE_URL"
GE_METER__LITELLM_RUNTIME_BASE_URL=$(terraform output -raw runtime_gateway_url)
unset GE_METER__LITELLM_RUNTIME_BASE_URLS
```

The API and workers use the `management_client_service_account` output. A
deployed process can run as that identity; members in
`control_plane_impersonator_members` can create a local impersonated ADC file.
Additional deployed identities can be listed in `management_invoker_members`. The public
runtime origin is passed to sandbox jobs without any IAM credential. Submit and
the worker both refuse
a gcpbatch gateway job whose address is `host.docker.internal`, `localhost`
or a loopback IP.

Virtual keys live in the gateway's database, so switching gateways strands the
routes minted on the old one; drain running jobs first, or list the old
control plane under `GE_METER__LITELLM_RETIRED_GATEWAYS` until they close.

## Tear down

The database has Terraform and Cloud SQL API deletion protection. An intentional
teardown requires a separately reviewed change disabling both protections before
destroying infrastructure. Backups remain disabled in this POC configuration; deletion
protection does not supply recovery. See the [gateway runbook](../../../okf/runbooks/platform-gateway-cloud-run.md#7-authbyok-hardening-and-recovery-gates)
for the remaining recovery and management-isolation gates.
