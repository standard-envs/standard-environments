---
type: runbook
title: "Runbook: Local WorkOS Setup"
description: "Configure matching API and web WorkOS settings privately in one developer checkout."
resource: "scripts/setup_local_workos.py"
tags: [runbook, workos, onboarding, local-development]
timestamp: "2026-10-01T18:33:10Z"
verified:
  by: "codex/local-workos-setup"
  at: "2026-10-01T18:33:10Z"
  method: "65 setup tests under the root hermetic pytest configuration, ruff, mypy and dependency-policy checks passed. Live owner sign-in and sign-out passed at localhost:3028, with shared owner identity and credential metadata; database and object-storage readiness passed. Staging localhost:3000/3028 callback and sign-out registrations confirmed on 2026-10-01, preserving hosted defaults."
  status: pass
sources:
  - resource: "scripts/setup_local_workos.py"
  - resource: "mise.toml"
  - resource: "pyproject.toml"
  - resource: "uv.lock"
  - resource: "packages/ge-core/tests/test_setup_local_workos_script.py"
  - resource: "web/src/lib/auth-config.ts"
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "services/api/src/ge_api/settings.py"
  - resource: "https://github.com/workos/authkit-nextjs/blob/main/README.md"
related:
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
---

# Runbook: Local WorkOS Setup

An owner can run `mise run dev:workos` to configure shared-staging WorkOS
authentication in one local checkout. It writes auth settings to the root `.env` and `web/.env.local`,
with permissions `0600`. Existing infrastructure settings stay in place.
The helper accepts only local environments and HTTP loopback origins.

## Before setup

The shared staging server API key is owner-only. It can manage WorkOS
invitations directly; GE's Owner-only invitation routes, loopback URLs and
`0600` file permissions do not restrict a key holder's WorkOS authority.
Do not distribute that key as contributor onboarding material.

Contributors ask for repository access and their own WorkOS invitation, then
use the hosted app until the owner provides an auth setup with independently
verified invitation restrictions or an isolated WorkOS environment. This helper
does not provision that setup or verify a key's authorization scope. An isolated
environment also needs its own approved GE identity mappings; do not switch
an existing shared-staging checkout's client or issuer to obtain access.

For the owner's local checkout, use the same WorkOS application as
`dev.general-environments.ai` so hosted and local login identify the same GE
account against the shared database. Obtain the owner's existing staging client
ID and server key privately. Developers' model API keys and OAuth tokens belong
in **Settings → Credentials** after sign-in.

Create a regular root `.env` with the owner-supplied database, Cloud SQL, GCS,
KMS vault and local Temporal settings. Configure approved GCP ADC/IAM access
separately. Give each worker checkout its own `GE_DEPLOYMENT_NAME`. The helper
does not provision infrastructure, grant IAM access, or validate database and
vault connectivity. It requires `GE_API_DATABASE_URL` to be present.

Do not symlink either env file or the web directory to another checkout.
The helper refuses symlinks,
malformed env files, duplicate assignments, mismatched existing WorkOS client
IDs, and exported variables that disagree with file settings. Unset a reported
export before retrying; process exports take precedence over env files.

On 2026-10-01 the owner approved and registered these staging URLs in WorkOS,
preserving the hosted defaults and invite-only access:

- Callback: `http://localhost:3000/auth/callback`
- Sign-out: `http://localhost:3000/auth/signed-out`
- Validation callback: `http://localhost:3028/auth/callback`
- Validation sign-out: `http://localhost:3028/auth/signed-out`

Keep the hosted initiate-login URL at its `/auth/start`. Accept an invitation
through that hosted app, then sign in from the local app. Custom ports require
matching callback and sign-out registrations. Open the browser at the exact
configured host; `localhost` and `127.0.0.1` have different cookie origins.

## Configure and verify

From the checkout root:

```bash
mise run dev:workos -- --client-id <owner-provided-client-id>
mise run dev:workos -- --check
```

The first command prompts for the staging API key without echoing it. For an
unattended setup, use `--key-file <private-file>` with a file owned by the
current user and permissions `0600`, or pass `WORKOS_API_KEY` through your
private environment tooling. Do not put the key on the command line. An
existing web API key is reused if no other source is supplied.

Setup switches this checkout from `dev_header` to `oidc`. It generates a cookie
password if none exists and preserves an existing valid password on repeat
runs. It sets `WORKOS_COOKIE_MAX_AGE=28800` (eight hours) when absent, preserves
a valid shorter duration, and refuses values outside 1..28800 seconds. It never copies provider credentials. It changes only the checkout
where it is invoked.
Both env files are staged before replacement; if the second write fails, the
first is restored. Temporary files have private permissions and ignored names.
`--check` reads both files without writing or printing configuration values.

Setup derives `GE_IDENTITY__OIDC_ISSUER` as
`https://api.workos.com/user_management/<client-id>`, matching the deployed
staging application. It refuses a different existing issuer because GE
identity mappings include the exact issuer. Leave `GE_IDENTITY__OIDC_AUDIENCE`
unset for this staging application. Setup and check refuse it in either env
file or the shell, including empty assignments; remove the assignment and
unset the exported variable before retrying.

The check verifies local auth settings, matching client IDs and issuer,
the staging key's shape, cookie password length and lifetime, callback origin,
distinct API/web origins, exported-variable consistency,
and file permissions. It does not contact WorkOS, prove that a key belongs to
the client, or check registered dashboard URLs. The owner must use a key
from the same staging environment as the client ID and keep its administrative
authority owner-only.

Restart the API and Next.js after configuration; the web embeds auth mode in
its client bundle at startup/build time. For the default ports, use
`mise run dev` and `mise run web` in separate terminals. For a worktree using
other ports:

```bash
mise run dev:workos -- --client-id <owner-provided-client-id> \
  --web-origin http://localhost:3117 --api-origin http://localhost:8117
mise run clis
export PATH="$PWD/.ge-data/tools/clis/bin:$PATH"
uv run uvicorn ge_api.main:app --host 127.0.0.1 --port 8117 --reload
# In a separate terminal:
cd web
pnpm dev --port 3117
```

The `mise run web` task pins its API URL to port `8001`; use the explicit
command above for a different pair. Follow the
[worktree runbook](isolated-worktree-dev-stack.md) for CORS and trial services.
Do not run migrations against the shared database as part of auth setup.

Open the chosen local origin, sign in, and confirm the account identity and
Settings access. Check that it is the same account used on the hosted app,
register personal model credentials, and verify sign-out. First login does not automatically
adopt `dev-admin` credentials; existing approved identity mappings are honored. Follow the
[foundation runbook](workos-auth-foundation.md) for account roles and auth flow.

## Verification status

The synthetic helper tests cover private writes, preserved infrastructure,
repeat setup, check-mode refusals, custom ports, env parsing, key redaction,
client/issuer mismatches, stale or empty file/shell audiences, exported
overrides, cookie lifetime bounds, distinct server origins, symlink refusal,
and rollback
after a partial write.
On 2026-10-01 the owner signed in through the staging Google login at
`http://localhost:3028`, reached `/benchmarks`, and opened Settings. The account
matched the existing shared owner mapping and showed 10 credential metadata
rows. API readiness reported healthy database and object storage. Sign-out
returned to `http://localhost:3028/auth/signed-out`.

This acceptance used a dedicated worktree on API port `8028` and web port `3028`.
The main checkout's existing dev-header stack was unchanged. Each new developer
must still verify their own invited identity and register their own provider
credentials.
