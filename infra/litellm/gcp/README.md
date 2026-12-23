# LiteLLM gateway on Cloud Run

The platform gateway as a private management origin plus a public,
inference-only origin that every lane can dial. Before this root existed the only
gateway ran on a laptop at `host.docker.internal:4000`, which a Batch VM
cannot resolve, so every gateway-routed gcpbatch trial made zero model calls
(ticket 166).

What it creates, all in the batch project:

- Cloud Run v2 service `ge-litellm-<env>` running the digest-pinned `litellm-proxy`
  image in the `ge` Artifact Registry repo (the mirrored `litellm-database` image with
  FastAPI, Pydantic, `pydantic-core`, `typing-inspection`, and `typing-extensions`
  replaced by `../uv.lock`'s), `--config /config/config.yaml` from
  `../config.yaml`, min 1 instance so the
  worker's 10 s control-plane calls never hit a cold start.
- Cloud Run v2 service `ge-litellm-<env>-runtime` with no secrets or database
  access, min 0 instances: the worker sends it one `/` request when it launches a
  gateway job, to start it while the VM boots; the request is best-effort and the agent's
  first call waits out a cold start. It forwards only the reviewed inference route allowlist to LiteLLM.
- Cloud SQL Postgres 16 (`db-f1-micro`, 10 GB) for LiteLLM's keys, budgets and
  registered models, reached over the Cloud SQL connector socket.
- Secret Manager secrets for the master key (generated), Prisma and direct database URLs,
  OpenRouter and CheaperInference keys, the rendered config, callbacks and gateway hook
  token; a service account that can read all of them and connect to the instance.
- A digest-pinned Cloud Run Job that refreshes CheaperInference registrations
  every six hours through Cloud Scheduler. Its identity can read only the
  LiteLLM master key and CheaperInference key.

The management service requires Cloud Run IAM plus the LiteLLM master key.
Only the runtime facade is public; job virtual keys still enforce model scope
inside LiteLLM.

## Apply

For the live cutover of an existing public gateway, first apply with
`export TF_VAR_legacy_public_management_enabled=true`, update the API and workers
to use the new management IAM audience and runtime output, then unset the variable
and apply again. The secure steady state (and default for fresh deployments) is
`false`, which removes `allUsers` from the LiteLLM service after callers have moved.

```bash
export TF_VAR_openrouter_api_key="$OPENROUTER_API_KEY"
export TF_VAR_cheaperinference_api_key="$CI_API_KEY"
# TF_VAR_control_plane_impersonator_members is required: set it from the root .env (.env.local.example).
# export TF_VAR_legacy_public_management_enabled=true  # stage-1 cutover of an existing public gateway only
GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"; export GOOGLE_OAUTH_ACCESS_TOKEN  # never print it
cd infra/litellm/gcp
terraform init -backend-config=bucket=<project>-tfstate
terraform apply
```

Terraform reads the token as Deploy's gateway job does (`deploy.yml`); without it,
it uses the machine's application-default login, which can be an impersonated service
account that cannot read the state bucket (`okf/runbooks/platform-gateway-cloud-run.md`, section 1).

`catalog_sync_image` must point at the immutable Artifact Registry digest built
from this checkout. The build script uses the same exact-pinned dependencies as
the runner images but selects the catalog-only entrypoint:

```bash
uv run python scripts/build_batch_runner_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge \
  --repository catalog-sync --image-version <commit> --provider catalogsync
```

Put the printed digest in `catalog_sync_image`'s default in the same PR. Deploy's `gateway` job updates both sync
jobs with it at the next release, and the next scheduled pass runs it.

The runtime facade runs the image pinned in `runtime_proxy_image`'s default. A change to
the facade's sources (its Dockerfile and every workspace package its lockfile export
installs) ships with a new image in the same PR, and
`cli/tests/test_gateway_runtime_pin.py` fails until it does. On beast, from a clean
checkout of the PR's commit, build and push it with the command below, then put the
printed digest in that default and the printed facade source sha256 on the comment line
above it:

```bash
uv run python scripts/build_gateway_runtime_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge
```

This script and `build_litellm_proxy_image.py` below refuse a dirty checkout, and build
from a snapshot of the tracked files their source sha256 covers, so an edit mid-build
cannot reach the image. `--allow-dirty` works only with `--no-push`, for a local test image.

The scheduled sync is idempotent and retires only stale rows marked
`ge_platform_provider=cheaperinference`. To run it immediately:

```bash
gcloud run jobs execute ge-litellm-<env>-catalog-sync --region <region> --wait
```

`litellm_image` is our `litellm-proxy` image: the mirrored upstream image, with FastAPI,
Pydantic, `pydantic-core`, `typing-inspection`, and `typing-extensions` replaced by the
versions `../uv.lock` locks (GHSA-f56c-v883-vx8r, CVE-2026-133424, CVE-2026-133429). A
change to `images/litellm-proxy/`, any locked overlay package, or the LiteLLM pin ships
with a new image in the same PR, and `cli/tests/test_litellm_proxy_pin.py` fails until it
does. On beast, from a clean checkout of the PR's commit, build and push it, then put the
printed digest in that default and the printed source sha256 on the comment line above it:

```bash
uv run python scripts/build_litellm_proxy_image.py \
  --registry us-east1-docker.pkg.dev/<project>/ge
```

Mirror a new LiteLLM version first, then point `images/litellm-proxy/Dockerfile`'s
`FROM` at the mirrored digest and rebuild:

```bash
docker pull --platform linux/amd64 ghcr.io/berriai/litellm-database:v<ver>
docker tag ghcr.io/berriai/litellm-database:v<ver> us-east1-docker.pkg.dev/<project>/ge/litellm-database:v<ver>
docker push us-east1-docker.pkg.dev/<project>/ge/litellm-database:v<ver>
gcloud artifacts docker images describe us-east1-docker.pkg.dev/<project>/ge/litellm-database:v<ver> --format="value(image_summary.digest)"  # the AR digest, not the local one
```

The build refuses when the base's LiteLLM is not the pin (mirror the pinned tag and update
the `FROM` digest; that does not retire the overlay), when any overlaid package in the
base is newer than the lock (refusing to downgrade), or when the base already meets every
overlaid package. Only the last means upstream ships every fix: set `litellm_image` to the
mirror and retire the overlay together, deleting `images/litellm-proxy/`,
`scripts/build_litellm_proxy_image.py`, `cli/tests/test_litellm_proxy_pin.py` with its
entries in `scripts/run_touched_tests.py` and `cli/tests/test_prepush_scope.py`, its two
rows in `packages/ge-core/tests/control_plane_allowlist.toml` and the `Built from` comment
in `variables.tf`. Read upstream's overlay packages first:
`gh api 'repos/BerriAI/litellm/contents/uv.lock?ref=v<ver>' --jq .content | base64 -d | rg -A1 '^name = "(fastapi|pydantic|pydantic-core|typing-inspection|typing-extensions)"$'`.

## Point the platform at it

```bash
export GE_METER__LITELLM_BASE_URL=$(terraform output -raw gateway_url)
export GE_METER__LITELLM_MASTER_KEY=$(gcloud secrets versions access latest --secret=$(terraform output -raw master_key_secret))
export GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE="$GE_METER__LITELLM_BASE_URL"
export GE_METER__LITELLM_RUNTIME_BASE_URL=$(terraform output -raw runtime_gateway_url)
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
Each person's call-record switch is not copied: a new gateway's callback asks the
API for it on that person's first call and keeps no record until the API has written it.
A gateway without `api_base_url` cannot ask the API for a missing switch, so that
person keeps no call records there until one is saved; a saved switch still decides.

## Tear down

The database has Terraform and Cloud SQL API deletion protection. An intentional
teardown requires a separately reviewed change disabling both protections before
destroying infrastructure. Backups and point-in-time recovery are enabled; deletion
protection does not supply recovery. See the [gateway runbook](../../../okf/runbooks/platform-gateway-cloud-run.md#7-authbyok-hardening-and-recovery-gates)
for the remaining recovery and management-isolation gates.
