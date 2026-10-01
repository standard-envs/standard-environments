---
type: runbook
title: "Runbook: Separate Worktree Dev Stack"
description: "Run a separate checkout with its own ports, local Temporal and deployment name against shared Cloud SQL, using WorkOS for contributor identity."
resource: "web/next.config.ts"
tags:
  - runbook
  - dev-stack
  - worktree
  - cors
  - dev-identity
  - litellm-gateway
  - worker-lanes
timestamp: "2026-10-01T20:26:18Z"
verified:
  by: "codex/developer-onboarding"
  at: "2026-10-01T20:26:18Z"
  method: "Restored the contributor block's non-secret required deployment switches and verified all scalar REQUIRED rows against deployment_switches.py; mode fixtures now preserve the isolated ge_test URL. 225 focused helper/template/switch tests pass, including alternate Next dev-file refusal, literal database URLs, canonical API/auth-variable names and literal cookie password parsing across Python and Next.js. Read against mise.toml, .env.local.example, web auth-config/next.config, Settings.job_temporal and local_temporal_is_loopback, and worker shared credential/estate maintenance. Replaced obsolete shared-local-database, symlinked-vault and dev-admin credential instructions. Read AuthKit session.js/cookie.js against its default wos-session cookie and added separate-profile guidance for different local cookie passwords. After the helper IPv4/environment-override fixes, repeated public-client PKCE sign-in without a WorkOS administration key, Settings metadata and local sign-out passed using the explicit http://127.0.0.1:8028 API origin on a separate API/web pair at 8028/3028; the example 8010/3010 pair and trial execution were not tested."
  status: pass
---

# Runbook: Separate Worktree Dev Stack

Follow [Contributing](../../CONTRIBUTING.md) for access and shared-cloud
configuration. A separate checkout needs its own root `.env`, web `.env.local`,
ports and `GE_DEPLOYMENT_NAME`; it does not isolate the shared database schema.
Do not symlink the owner's `.env` or `.ge-data` into a new developer's checkout.

## Choose ports and identity

The standard tasks use API port 8001, web port 3000 and Temporal port 7233.
For a second stack, this example uses 8010, 3010 and 7240, with Temporal UI 8240.
Check for listeners before starting them:

```bash
lsof -nP -iTCP:8010 -iTCP:3010 -iTCP:7240 -iTCP:8240 -sTCP:LISTEN
```

In the checkout's root `.env`, retain its owner-approved Cloud SQL/GCS/KMS values
and set a unique deployment name and local workflow endpoint:

```dotenv
GE_ENVIRONMENT_NAME=local
GE_DEPLOYMENT_NAME=local-yourname-yourbranch
GE_TEMPORAL__ENDPOINT=localhost:7240
GE_TEMPORAL__NAMESPACE=default
GE_API_CORS_ORIGINS='["http://localhost:3010"]'
GE_IDENTITY__BACKEND=oidc
```

The backend also needs the WorkOS client and issuer from the contributor guide.
The owner registers `http://localhost:3010/auth/callback` and
`http://localhost:3010/auth/signed-out` on that staging application. Set the web
origins in this checkout's `web/.env.local`, retaining its private cookie password
and leaving `WORKOS_API_KEY` empty for contributor PKCE login:

```dotenv
GE_ENVIRONMENT_NAME=local
GE_IDENTITY__BACKEND=oidc
GE_WEB_ORIGIN=http://localhost:3010
GE_API_INTERNAL_URL=http://127.0.0.1:8010
NEXT_PUBLIC_WORKOS_REDIRECT_URI=http://localhost:3010/auth/callback
```

Use `localhost` consistently in the browser and callback URLs. Localhost cookies
are shared across ports; use separate browser profiles for WorkOS stacks with
different cookie passwords so one stack does not overwrite another's session.
WorkOS mode sends
browser requests through the authenticated `/api/ge` bridge. Dev-header identity
is the owner's local workflow; its preset users and credentials are shared across
stacks, not personal accounts.

## Start this checkout's services

Run each command from this checkout in a separate terminal:

```bash
mise run clis
PATH="$PWD/.ge-data/tools/clis/bin:$PATH" WATCHFILES_FORCE_POLLING=true \
  uv run uvicorn ge_api.main:app --host 127.0.0.1 --port 8010 --reload \
  --reload-dir services --reload-dir packages --reload-dir cli
```

```bash
pnpm --dir web dev --port 3010
```

```bash
temporal server start-dev --ip 127.0.0.1 --port 7240 --ui-port 8240 \
  --db-filename .temporal-dev.db
```

```bash
mise run worker
```

`mise run web` fixes the standard API URL and web port; use the explicit command
above for this port pair. API and worker load the same root `.env`. Local settings
refuse a non-loopback Temporal endpoint. Do not inherit hosted Temporal TLS settings.

Check `/health/ready`, sign in through the web, and verify the account and its
Settings credentials. A healthy readiness response proves database and storage
connectivity; it does not prove login, vault access, image availability or a trial.

## Shared resources and optional execution

Deployment names separate job dispatch/execution queues. They do not separate
schema changes, subscription refreshes or remote-estate reconciliation. The worker
checks the database's Alembic head at startup; a branch that adds a migration must
coordinate with the owner rather than applying it to the shared database.

The dataset queue is configured separately from deployment-scoped job queues.
Start an orchestrator only for dataset/image workflow work, with an owner-approved
queue and build host. Do not compete with Beast's release worker accidentally.

Trials need a configured lane, accessible task images and the signed-in user's
selected agent/judge credentials. Gateway-only harnesses additionally need the
owner's gateway configuration. A cloud VM cannot reach a laptop's
`localhost` or `host.docker.internal` gateway. See the
[platform gateway runbook](platform-gateway-cloud-run.md) and
[worker runbook](worker-loop.md).

Image building and dataset catalog work may need Beast access as described in
[Contributing](../../CONTRIBUTING.md#6-optional-beast-access) and the
[dataset readiness runbook](dataset-image-readiness.md). Dataset and credential
UUIDs must be resolved in the configured database/account.

## Empty local experiments

`mise run dev:db` creates and migrates `ge_test_dev_<user>` on local Postgres.
It does not seed shared datasets or copy vault material. The isolated block in
`.env.local.example` uses local storage and a file vault for disposable experiments;
it is not the shared onboarding setup. A seeded developer-database workflow remains
separate work. Never run shared-bucket deletion/GC from an isolated database: its
reachability checks cannot see another database's references.
