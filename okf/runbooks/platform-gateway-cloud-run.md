---
type: runbook
title: "Runbook: Platform Gateway on Cloud Run"
description: "Deploy, point stacks at, verify, size, rotate and tear down the Cloud Run LiteLLM gateway and its Cloud SQL key store, including the three apply failures met on the first deploy, a recurring plan diff, and the interim tunnel topology for a laptop gateway."
resource: "infra/litellm/gcp/main.tf"
tags:
  - runbook
  - litellm
  - cloud-run
  - cloud-sql
  - model-gateway
  - gcp-batch
  - terraform
timestamp: "2026-12-03T00:15:00Z"
status: stable
sources:
  - "infra/litellm/gcp/main.tf"
  - "infra/litellm/gcp/README.md"
  - "infra/litellm/config.yaml"
  - "infra/litellm/callbacks/ge_callbacks.py"
  - "infra/litellm/sync_cheaperinference.py"
  - "packages/ge-core/src/ge_core/adapters/openrouter_sync.py"
  - "packages/ge-core/src/ge_core/adapters/provider_sync_cli.py"
  - "infra/litellm/gcp/tests/security.tftest.hcl"
  - "infra/control-plane/modules/cloud-sql/main.tf"
  - "packages/ge-core/src/ge_core/config.py"
verified:
  by: "claude/own-key-real-model-name"
  at: "2026-10-06T01:30:39Z"
  method: "Own-key routes (2026-10-05, PR 737 review): the gateway-switch paragraph adds the hand step for users' own-key entries on a gateway being retired; read the added sentences against sweep_stale_login_models (filters on the current lifecycle's gateway_id), ensure_login_model (a row whose gateway_id differs is registered on the current gateway and overwritten) and LiteLlmProxyClient.delete_model; no other passage of the runbook is touched. Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: OKF sweep (2026-10-02): read the deploy snippet, tear-down bullet and hardening table against infra/litellm/gcp/main.tf (connector_enforcement, ssl_mode, both deletion protections, runtime invoker IAM). Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's only change is the version window, which no step here names."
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
`ge-litellm-<env>-pg`, eight Secret Manager secrets, and a scheduled catalog
sync Cloud Run Job with separate execution and invocation identities.
Background and alternatives: ADR-0007. First deployed 2026-09-03 to
`general-envs-poc-20260824`, region `us-east1`.

## 1. Deploy or update

```bash
REPO_ROOT=$(git rev-parse --show-toplevel)
set -a; source "$REPO_ROOT/.env"; set +a
export TF_VAR_openrouter_api_key="$OPENROUTER_API_KEY"     # from the repo .env, never a tfvars file
export TF_VAR_cheaperinference_api_key="$CI_API_KEY"
GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"; export GOOGLE_OAUTH_ACCESS_TOKEN  # never print it
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" init -backend-config=bucket=<project>-tfstate
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" plan
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" apply
```

Export `GOOGLE_OAUTH_ACCESS_TOKEN` from your `gcloud` login before `init`, `plan` and
`apply`, as Deploy's gateway job does in `deploy.yml`. Without it Terraform uses the
machine's application-default login, which can be an impersonated service account
without the rights: on beast it is `ge-dev-runtime`, and `init` fails with a 403 on
`storage.objects.list` for the `<project>-tfstate` bucket (2026-12-12). Never echo or
log the token.

An edit to `infra/litellm/config.yaml` creates a config secret version and changes
the gateway service template to that version. Apply rolls a new revision so
LiteLLM loads the changed configuration at startup.

Every secret version in this root sets `deletion_policy = "ABANDON"` (2026-11-30).
The apply of 3535a75 replaced config version 8 and callbacks versions 4 and 5 and
destroyed them before its new revision was Ready. That revision then failed to start,
so traffic stayed on the old revision, which mounted the destroyed versions and could
not start another instance. Terraform now only forgets a replaced version, which stays
enabled in Secret Manager for any revision still mounting it; destroy one by hand
(`gcloud secrets versions destroy`) once no revision mounts it. `DISABLE` would strand
the revision too, since a disabled version cannot be mounted. Before any apply, Deploy
refuses a saved plan of any root that destroys a version whose state holds another policy,
or leaves a version on a policy other than `ABANDON` (`scripts/terraform_roots.py check-plan`, [the main VM
runbook](main-vm.md) "After a merge that changes the VM's config"). Terraform destroys a
replaced version with the policy in its state, not the one being applied, so a hand
apply that replaces a version whose state still holds `DELETE` applies the policy alone
first. `-target` picks the resource, not the attribute: with its other inputs (such as
`secret_data`) put back to their applied values, plan that version (`-target`) and apply
only when the plan's one change is the in-place `deletion_policy` update, then restore
the inputs and apply the replacement.

A release whose commit changes anything under `infra/litellm/`, or the worker retention file
its `call_records.tf` reads, is applied by Deploy's `gateway` job (2026-11-30); before that no workflow applied this root, and the callbacks secret
stayed at its 2026-11-11 version while main moved on. The job runs on beast with
beast's own gcloud login and reads both provider keys from the state's secret
versions (`scripts/gateway_provider_keys.sh`), masked in the run's log. The keys still
reach beast: they sit in the plan and drift steps' environment, and Terraform writes them
in cleartext into the saved plan file under `$RUNNER_TEMP`, which the job deletes when it
ends. It plans only the services and jobs in the job's `SERVICES`,
`google_cloud_run_v2_service.gateway`, `google_cloud_run_v2_service.runtime_proxy`
(the runtime facade, since 2026-12-01) and the jobs `google_cloud_run_v2_job.catalog_sync` and
`google_cloud_run_v2_job.openrouter_catalog_sync` (since STA-1500), and what they depend on. It runs
`last-release.sh`, `deploy_decide.py`, `terraform_roots.py` and the guard from the
workflow's own revision, as the `apply` job does, and plans the merge's own `infra/litellm/`
files and, when the merge holds it, the worker's `call_record_retention.json`, which
`call_records.tf` reads (both are `deploy_decide.py`'s `GATEWAY`, so a change to either runs
the job), taken with `git archive`, in the one root that merge's `infra/terraform-roots.toml`
gives the `gateway` job (red unless it gives exactly one), with the Terraform that merge's
`mise.toml` pins, since its root requires that exact version.
`scripts/terraform_roots.py check-plan` first refuses the plan when it destroys a secret
version whose state holds a policy other than `ABANDON`, or leaves one on such a policy.
`scripts/gateway_plan_guard.py` then admits the plan only when every change is a new
version of a secret either service mounts, a change to any secret version that only
Terraform's state holds (its `deletion_policy`, with nothing else changed or unknown;
the env-var secrets' versions are in the plan through the service's `depends_on`),
or an in-place update of a service or job in `SERVICES`. It also admits the direct database URL secret,
its enabled versions, and a secretAccessor grant to the gateway service account. It checks
their project, secret and account before admitting them. Any
other change (a provider key, the database, a bucket, a replaced service) fails the
job, and you apply it by hand with the commands above. Each apply is a GitHub
Deployment with task `gateway-release`. The job diffs its commit against the last
successful one (`last-release.sh gateway-sha`). When the newest attempt did not succeed
(`last-release.sh gateway-failed`), any later merge applies again even if its diff from
the last success is empty, as after a revert of the failed change; a merge older than
that attempt applies nothing, since the failure may have left the newer commit partly
live, and one older than the last apply applies nothing either. A failed attempt's commit
that git cannot place in the job's full-history checkout is off main, so the job retries the
merge's commit; any other git error stops the decision. When an older release's job replaces a newer one
waiting in `gateway-apply`, nothing retries it: a new release of the newer commit applies it
(ADR-0028, `okf/runbooks/main-vm.md`). The job holds only
`contents: read` and `deployments: write` (no OIDC grant, since beast's own gcloud login
applies), and only its three Deployment steps get the GitHub token. It does not run on a rollback
dispatch, while `DEPLOY_PAUSED` is set, or when Deploy's `build` job failed (ADR-0028). The call-records bucket,
Pub/Sub and IAM are outside the target. After the targeted apply, and also when the guard
found nothing to apply, the job plans the whole root again with
`scripts/terraform_apply_root.sh --check`, as the `terraform` job checks its roots: a
plan that still shows any change, or that fails, turns the job red with a `Terraform drift`
error, and you apply what it names by hand with the commands above. Until 2026-12-01 that
plan only warned, and `runtime_proxy`'s image pinned by #2479 went unapplied for ten days.
The check runs only on a run that plans, so a hand-made change to the root that no merge
under `infra/litellm/` follows is not caught until the next one.
An in-place service or job update is admitted whole: an image, env or scaling change merged to
`main.tf` rolls out like an image release, its PR being the review.

The callbacks secret holds
`ge_callbacks.py` and, as further versions, `ge_call_records.py` (2026-11-10)
and `ge_cache_rules.json` (2026-11-11), all mounted at `/callbacks` (Cloud Run
cannot nest them under `/config`) with `PYTHONPATH=/callbacks`. Each version is
pinned on the template, so editing any of the three rolls a revision the same
way a config edit does. `ge_cache_rules.json` is not edited by hand:
`scripts/gateway_cache_rules.py` writes it from the provider upstream registry,
and `ge_callbacks.py` reads it at import, so every revision must mount it
(`test_the_gateway_mounts_every_file_beside_the_hook`). Besides refusing a call
whose named credential holds no key, `ge_callbacks.py` fills the end cache marker of a
chat or `/v1/messages` call that already holds an assistant turn and 1 to 3 client
markers (`fill_end_marker`, 2026-11-20); any other call goes as the client sent it. The service
also gets `GE_CALL_RECORDS_BUCKET`, the `<project>-gateway-calls` bucket that
`call_records.tf` makes; with it unset, no call record is written. Before the response checks in
section 3, inspect the serving revision and its mounted secret version:

```bash
GATEWAY_SERVICE=ge-litellm-poc  # use the service for the applied environment
GATEWAY_PROJECT=general-envs-poc-20260824
GATEWAY_REGION=us-east1
gcloud run services describe "$GATEWAY_SERVICE" --project "$GATEWAY_PROJECT" \
  --region "$GATEWAY_REGION" --format='yaml(status.traffic,status.latestReadyRevisionName)'
# For every revision receiving traffic, substitute its name from the output above.
GATEWAY_REVISION="<serving-revision>"
gcloud run revisions describe "$GATEWAY_REVISION" --project "$GATEWAY_PROJECT" \
  --region "$GATEWAY_REGION" --format='yaml(metadata.name,spec.volumes)'
terraform -chdir="$REPO_ROOT/infra/litellm/gcp" console <<'EOF'
google_secret_manager_secret_version.config.version
EOF
```

The traffic-serving revision must mount the numeric config secret version from
the applied Terraform state; a `latest` mount or traffic on an older config
version does not verify this rollout. Then use section 3 to check responses.

Management isolation is a two-stage cutover. First plan/apply with
`TF_VAR_legacy_public_management_enabled=true` to create and verify the runtime
facade without removing the old invocation grant. Point and restart the API and
workers using section 2, prove mint/infer/usage/revoke, then unset that variable
and review the final plan that removes the management `allUsers` member. Never
leave the legacy switch enabled after the final negative-route checks. The POC finished the second stage on 2026-10-12:
an anonymous `/health/liveliness` now returns 403, and the main VM's runtime
account holds the invoker grant.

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
stale rows carrying the CheaperInference provider tag, and keeps the row of a
model whose entry it could not read; while the list holds an entry with no id it
retires nothing, and its log names the rows that stay. It does not touch
OpenRouter or self-hosted registrations. An empty usable provider catalog fails
before any gateway writes, preserving the last known roster. Alerting on repeated scheduler or job
failures remains an operational follow-up; use the execution list during the
POC.

Both sync CLIs allow each gateway call 120 seconds (`SYNC_GATEWAY_TIMEOUT_SECONDS`), not the
client's 10, because the job's first call can reach a gateway instance that is still
starting, which takes about 60 seconds; the attempt of 2026-11-23 06:18:58Z exited 1 on an
unreachable gateway while one started, and its retry passed (the exact call is not logged). Like any code change, it reaches the job when `catalog_sync_image` moves.

The OpenRouter exact-row job uses the same image and service account. Its
command is `python -m ge_core.adapters.provider_sync_cli` with
`GE_PROVIDER_SYNC_ID=openrouter`, because the image entrypoint is the
CheaperInference CLI and does not read that variable. It has no scheduler:
the CheaperInference job above is the one reconcile. The
OpenRouter task timeout is 1800 seconds, one unmeasured pass for sequential
model writes. The container has the master key and not the OpenRouter key:
the catalog is public, and the CLI skips the key when the provider row is
`catalog_public`. An empty or invalid catalog fails before any gateway write.
A few dropped rows are kept and not retired; a row that left the catalog is
retired, unless the catalog holds an entry with no id. The sync touches only
rows tagged `ge_platform_provider=openrouter` and leaves the static wildcard
rows in `config.yaml`. A code change reaches the job only when
`catalog_sync_image` moves. Trigger it with the `openrouter_catalog_sync_job`
output the same way as `catalog_sync_job`.

A fresh apply takes about 12 minutes; Cloud SQL is 10 of them. Three apply
failures met on the first deploy, one met on a version bump, and one recurring
plan diff, each with its fix already in `main.tf`:

| Symptom | Cause | Fix in place |
| --- | --- | --- |
| `Invalid Tier (db-f1-micro) for (ENTERPRISE_PLUS) Edition` | The API defaults new instances to Enterprise Plus, which has no shared-core tiers | `edition = "ENTERPRISE"` (the ordinary edition, about $9/month) |
| `Image '…@sha256:…' not found` | `docker push` to Artifact Registry stores a different manifest digest than the ghcr.io one Docker shows locally | `litellm_image` is the digest from `gcloud artifacts docker images describe` |
| The revision exits 2 at startup: `Lost or could not establish v2 migration coordination with the database: P1001: Can't reach database server at `localhost:5432` | LiteLLM 1.109.0's v2 migration resolver (litellm-proxy-extras 0.4.113) drops the database URL's `host` query parameter before it connects with psycopg, so the `?host=/cloudsql/...` socket URL dials TCP on localhost | `USE_V2_MIGRATION_RESOLVER=false` keeps Prisma on the socket. A secret-backed `DIRECT_URL` puts the encoded socket in the URI authority for LiteLLM's psycopg index repair and request-log index builds; `DATABASE_URL` and `LITELLM_DATABASE_URL` (the name `config.yaml` reads) both retain the Prisma form. |
| `The user-provided container ran out of memory` | LiteLLM plus Prisma generation needs more than 1 GiB at startup | `memory = "2Gi"` |
| Every plan shows the gateway's volumes or their mounts swapping places | Cloud Run returns the volumes and mounts in its own order, `config`, `callbacks`, `cloudsql` since the callbacks volume was added, and Terraform compares them by position | `main.tf` declares the volumes and their mounts in that order (2026-10-12 for `config` and `cloudsql`; `callbacks` moved ahead of `cloudsql` 2026-12-01, when the plan for PR 3044 showed them swapping) |

Mirroring a new LiteLLM version:

```bash
V=1.100.4
docker pull --platform linux/amd64 ghcr.io/berriai/litellm-database:v$V
docker tag ghcr.io/berriai/litellm-database:v$V us-east1-docker.pkg.dev/<project>/ge/litellm-database:v$V
docker push us-east1-docker.pkg.dev/<project>/ge/litellm-database:v$V
gcloud artifacts docker images describe us-east1-docker.pkg.dev/<project>/ge/litellm-database:v$V \
  --format="value(image_summary.digest)"                   # this digest goes in variables.tf
```

`litellm_image` is not the mirror itself but `litellm-proxy`, the mirror with FastAPI,
Pydantic, `pydantic-core`, `typing-inspection`, `typing-extensions`, `dnspython`,
`filelock` and `oauthlib` replaced by `infra/litellm/uv.lock`'s versions
(GHSA-f56c-v883-vx8r, STA-382; CVE-2026-133424 and CVE-2026-133429,
`F-litellm-pydantic-cves`; the last three in
`okf/research/dependabot-2026-12-22.md`). After mirroring, point
`images/litellm-proxy/Dockerfile`'s `FROM` at the mirrored digest, then build on beast
from a clean checkout and record the printed digest and source sha256 in `variables.tf`
(`cli/tests/test_litellm_proxy_pin.py` fails until you do):

```bash
uv run python scripts/build_litellm_proxy_image.py --registry us-east1-docker.pkg.dev/<project>/ge
```

The build refuses a base whose LiteLLM is not the pin (mirror the pinned tag and update
the `FROM` digest; that does not retire the overlay), a base newer than the lock on any
overlaid package, or a base that already meets every overlaid package. Only the last
means upstream ships every fix: point `litellm_image`
at the mirror and retire the overlay together, deleting `images/litellm-proxy/`,
`scripts/build_litellm_proxy_image.py`, `cli/tests/test_litellm_proxy_pin.py` with its
entries in `scripts/run_touched_tests.py` and `cli/tests/test_prepush_scope.py`, its two
rows in `packages/ge-core/tests/control_plane_allowlist.toml` and the `Built from`
comment in `variables.tf`. Read upstream's overlay packages at the new tag first:
`gh api 'repos/BerriAI/litellm/contents/uv.lock?ref=v<ver>' --jq .content | base64 -d | rg -A1 '^name = "(fastapi|pydantic|pydantic-core|typing-inspection|typing-extensions|dnspython|filelock|oauthlib)"$'`.

The same image replaces orjson with `images/litellm-proxy/orjson_stand_in.py`, because no
orjson release fixes its advisories (`okf/research/dependabot-2026-12-22.md`). It has only
the orjson names LiteLLM and FastAPI use today, so before a LiteLLM upgrade search the new
release for `orjson.` and add any name it lacks. Keep `images/litellm-proxy/` until orjson
is fixed, even if upstream ships every overlaid package. Once it is fixed, delete the
stand-in, its two Dockerfile steps, `STAND_IN` and its staging line in the build script,
the orjson check in `check_overlay.py`, and the stand-in's tests.

The facade image (`runtime_proxy_image`) is built the same way with
`scripts/build_gateway_runtime_image.py` and held by `cli/tests/test_gateway_runtime_pin.py`.
Both build scripts refuse a dirty checkout and build from a snapshot of the tracked files
their source sha256 covers, so an edit mid-build cannot reach the image; `--allow-dirty`
works only with `--no-push`, for a local test image (STA-460, 2026-12-05).

Before moving `litellm_image`, start the built image against a Postgres that
listens only on a unix socket, with a `?host=` URL like the service's: 1.109.0
passed review and CI and still could not start on Cloud Run (2026-11-30). Start it
once without `USE_V2_MIGRATION_RESOLVER=false` too, and drop that env from `main.tf`
once a release's v2 resolver keeps `?host=`.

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
Members explicitly listed in `control_plane_impersonator_members` (a required
`TF_VAR_*` from the owner's root `.env` and Deploy's secret) may create a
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
Users' own-key entries (`ge-own-*`) stay on the gateway they were written to and the
sweep covers the current gateway only. Before the old gateway is retired, delete those
entries there and run `UPDATE gateway_login_models SET removed_at = now() WHERE
gateway_id = '<old base_url>'`; each login's next run writes its entry on the new gateway.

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
gcloud run services describe ge-litellm-<env> --region <region> \
  --format='value(status.traffic[].revisionName,status.traffic[].percent)'  # one revision at 100
gcloud run revisions describe <that revision> --region <region> \
  --format='value(spec.containers[0].image)'                          # the litellm_image digest
```

The service template's image is not enough: Cloud Run can keep traffic on an older
revision after a deploy, so read the image of the revision that holds the 100%.

An unauthenticated `GET $RUNTIME/v1/models` and a `POST $RUNTIME/v1/chat/completions` with
`Authorization: Bearer sk-invalid` both answer LiteLLM's 401 before and after an image
change; they prove the proxy starts and routes, not which FastAPI it runs. The image's
build asserts that (`images/litellm-proxy/check_overlay.py`).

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

The runtime proxy scales to zero (`runtime_min_instances`, 2026-11-10): the worker sends it
one request to `/` (Cloud Run's front answers `/healthz` on a run.app address itself
and starts no instance) when it launches a gateway job (`wake_gateway_at_launch`), minutes
before the agent's first call. LiteLLM keeps one instance, because it takes about 60 s to
start and the worker's control calls allow 10 s.

Idle: LiteLLM's one warm instance plus `db-f1-micro` (the proxy at zero). The
checked-in configuration sets `cpu_idle = false` on the gateway so it keeps its CPU
between requests, because LiteLLM's scheduled jobs (spend updates, model and
credential reloads) timed out against its Prisma engine on the warm instance while
Cloud Run throttled it (2026-11-13/14). The setting takes effect at the next manual
`terraform apply` (section 1); until then the live gateway still throttles. After
the apply, Cloud Run bills every instance for its whole life at us-east1's instance-based rates
($0.000018 per vCPU-second, $0.000002 per GiB-second): about $0.08 an hour per
1 vCPU, 2 GiB instance, or about $58 a month for the warm one before the free tier.

On one day's traffic (2026-11-13/14: 5,491 requests, 19,920 active and 70,560 idle
instance-seconds), that estimate is about $28 a month more than request-based
billing, which bills only the min instance's idle time at its idle rate. It is
computed from those rates and not checked against a bill. The check that the CPU
setting works is the gateway's log: `textPayload="httpx.ConnectTimeout"` counted
134 lines in that day with throttled CPU, and should count none in a day after the apply.

Raise `max_instances` for large benchmarks. Each scaled-out instance is billed at
the hourly rate above until Cloud Run stops it after its traffic ends, so a
benchmark that scales to ten instances costs about $0.80 an hour while they run.
The database is the ceiling and can be resized in place (`sql_tier`). Cloud SQL's smallest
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
- Tear down: the checked-in configuration enables Terraform and Cloud SQL API
  deletion protection. An intentional teardown needs a reviewed change disabling
  both protections first. Backups and point-in-time recovery are on since gateway
  keys (2026-11-08). On 2026-12-03 a point-in-time clone restored the database in
  32 min 12 s, and every stored credential and model value decrypted with the
  live master key ([clone drill](cloud-sql-clone-drill.md)).
- A `ge-sk-cred-*` row is the gateway's copy of a saved key. A call that finds it
  missing, or overwritten with `ge-revoked`, asks the API to copy the key in again
  (`POST /internal/gateway/saved-keys`) and is refused when the owner has none live
  (`_serve_from_saved_key`); it never runs on the gateway's own provider key. Deleting
  or blanking a row therefore revokes nothing: revoke the saved key itself.
- A `ge-rec-*` row is the gateway's copy of a person's call-record switch. A recorded
  call that finds it missing asks the API to write it from `users.record_gateway_calls`
  (`POST /internal/gateway/record-switch`) and keeps no record until the API has
  written it, so a new gateway database needs no copy of these rows.
- The facade's public name: `runtime_public_domain` maps it with a Cloud Run domain
  mapping; `terraform output runtime_public_domain_records` gives the DNS record to
  add at Cloudflare, DNS only so Google can issue the certificate.


## 7. Auth/BYOK hardening and recovery gates

**2026-09-05 local configuration evidence only:** this PR11 foundation checks in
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
| GE database | Separate instance; backups and PITR enabled; seven retained backups and seven days of transaction logs; dual deletion protection; connector enforcement; runtime and migrator IAM accounts | Effective database grants and impersonation policy. Backups read SUCCESSFUL and an isolated restore was rehearsed on 2026-12-03 ([clone drill](cloud-sql-clone-drill.md)) |
| LiteLLM database | Connector mount and client IAM; enforced connector, encrypted-only transport and dual deletion protection (`main.tf` sets all four); backups and PITR enabled since 2026-11-08 (#1650), retention left at the provider default | Approved retention and cost, live connector verification. Backups read SUCCESSFUL and a separate recovery exercise ran on 2026-12-03 ([clone drill](cloud-sql-clone-drill.md)) |
| Gateway HTTP administration | LiteLLM origin has named IAM invokers; a secretless public facade allowlists runtime inference routes | Protected plan, live negative management tests, direct-origin bypass denial, and a budgeted inference canary |
| Gateway database role | One password-based `litellm` database user; startup image owns migration behavior | Inspect pinned image's runtime/migration requirements, then split and verify actual SQL privileges without breaking startup |
| Encryption and secret recovery | Master key, database URL, platform upstream key and config are in Secret Manager; secret versions also occur in Terraform state | Designate operator access. On 2026-12-03 every credential and model value in an isolated restore decrypted under master key version 1 (the only version; no salt key is set) ([clone drill](cloud-sql-clone-drill.md)) |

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
   product RPO/RTO. LiteLLM has backups and point-in-time recovery configured and one
   exercised restore (2026-12-03), but no agreed RPO/RTO.
2. Inventory recoverable secret version identifiers and encryption dependencies
   outside database backups. Restrict Terraform state and backup access; a database
   backup alone does not restore keys, secret versions or authorization state.
   The [STA-359 independent export proposal](nightly-database-dumps.md#independent-cloud-sql-exports-sta-359)
   adds a separate project bucket path for both SQL dumps; Dave owns project
   and IAM provisioning, and its export/import rehearsal is not verified yet.
3. Restore each database into an isolated destination with no production routes,
   workers or upstream access. Retain original databases and key versions. Verify
   expected records and decryption using synthetic fixtures; measure actual recovery
   time and data loss without printing recovered credentials.
4. Reconcile revocations, disabled users, cancelled runs and expired grants against
   current authority before any restored service accepts traffic (PR14/16). Prove an
   older backup cannot reactivate a revoked credential or resume a cancelled job.
   For app session revocations, follow the
   [STA-359 reconcile procedure](cloud-sql-clone-drill.md#reconcile-session-revocations-before-a-recovered-app-accepts-traffic-sta-359).
   This procedure has not yet been exercised on a restored service.
5. Record the restore point, software version, secret version identifiers, negative
   authorization results and operator sign-off. Until then, restored data remains
   isolated and PR11's restore acceptance is unverified.

The 2026-12-03 [clone drill](cloud-sql-clone-drill.md) did item 3 for both databases,
except that it checked real records (printing counts only) instead of synthetic
fixtures. Each database went into a same-project clone that nothing routes to. The
live instances and the one master key version stayed untouched, and the drill measured
restore time and data loss. For item 5 it recorded the restore points, LiteLLM 1.109.0
and master key version 1. Items 1, 2 and 4, the negative authorization results and the
operator sign-off are still open, so PR11's restore acceptance remains unverified.
