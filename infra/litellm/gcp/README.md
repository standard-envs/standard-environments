# LiteLLM gateway on Cloud Run

The platform gateway as one public https origin that every lane can dial: the
laptop Docker lane and GCP Batch VMs alike. Before this root existed the only
gateway ran on a laptop at `host.docker.internal:4000`, which a Batch VM
cannot resolve, so every gateway-routed gcpbatch trial made zero model calls
(ticket 166).

What it creates, all in the batch project:

- Cloud Run v2 service `ge-litellm-<env>` running the digest-pinned
  `litellm-database` image mirrored into the `ge` Artifact Registry repo,
  `--config /config/config.yaml` from `../config.yaml`, min 1 instance so the
  worker's 10 s control-plane calls never hit a cold start.
- Cloud SQL Postgres 16 (`db-f1-micro`, 10 GB) for LiteLLM's keys, budgets and
  registered models, reached over the Cloud SQL connector socket.
- Secret Manager secrets for the master key (generated), database URL,
  OpenRouter key and the rendered config; a service account that can read
  exactly those and connect to the instance.
- A digest-pinned Cloud Run Job that refreshes CheaperInference registrations
  every six hours through Cloud Scheduler. Its identity can read only the
  LiteLLM master key and CheaperInference key.

Roughly $15/month idle. Authentication is LiteLLM's own master and virtual
keys; the URL is public and unauthenticated at the Cloud Run layer.

## Apply

```bash
export TF_VAR_openrouter_api_key="$OPENROUTER_API_KEY"
export TF_VAR_cheaperinference_api_key="$CI_API_KEY"
cd infra/litellm/gcp
terraform init -backend-config=bucket=<project>-tfstate
terraform apply
```

`catalog_sync_image` must point at the immutable Artifact Registry digest built
from this checkout. The build script uses the same exact-pinned dependencies as
the runner images but selects the catalog-only entrypoint:

```bash
uv run python scripts/build_batch_runner_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge \
  --repository catalog-sync --image-version <commit> --provider catalogsync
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
unset GE_METER__LITELLM_RUNTIME_BASE_URL GE_METER__LITELLM_RUNTIME_BASE_URLS
```

Both the API and every worker need the same three. With one public origin the
runtime address equals the control-plane address, so the per-lane map
`GE_METER__LITELLM_RUNTIME_BASE_URLS` is only for a laptop gateway plus a
tunnel (`{"gcpbatch": "https://<tunnel>"}`). Submit and the worker both refuse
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
