---
type: runbook
title: "Runbook: Local WorkOS Setup"
description: "Configure matching API and web WorkOS settings privately in one developer checkout."
resource: "scripts/setup_local_workos.py"
tags: [runbook, workos, onboarding, local-development]
timestamp: "2026-10-01T17:21:19Z"
verified:
  by: "codex/local-workos-setup"
  at: "2026-10-01T17:21:19Z"
  method: "Read against setup_local_workos.py, auth-config.ts, ge_core.config and ge_api.settings; 19 focused setup tests passed. No real WorkOS login or dashboard change performed."
  status: pass
sources:
  - resource: "scripts/setup_local_workos.py"
  - resource: "mise.toml"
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

Run `mise run dev:workos` to configure WorkOS authentication in one local
checkout. It writes auth settings to the root `.env` and `web/.env.local`,
with permissions `0600`. Existing infrastructure settings stay in place.
The helper accepts only local environments and HTTP loopback origins.

## Before setup

Ask the owner for repository access, a WorkOS invitation, the existing staging
application's client ID, and its server API key through an approved private
channel. Use the same WorkOS application as `dev.general-environments.ai` so
hosted and local login identify the same GE account against the shared database.
The API key is application configuration; developers' model API keys and OAuth
tokens belong in **Settings → Credentials** after sign-in.

Create a regular root `.env` with the owner-supplied database, Cloud SQL, GCS,
KMS vault and local Temporal settings. Configure approved GCP ADC/IAM access
separately. Give each worker checkout its own `GE_DEPLOYMENT_NAME`. The helper
does not provision infrastructure, grant IAM access, or validate database and
vault connectivity. It requires `GE_API_DATABASE_URL` to be present.

Do not symlink either env file to another checkout. The helper refuses symlinks,
malformed env files, duplicate assignments, mismatched existing WorkOS client
IDs, and exported variables that disagree with file settings. Unset a reported
export before retrying; process exports take precedence over env files.

The owner registers these additional staging URLs in WorkOS, preserving the
hosted URLs and invite-only access:

- Callback: `http://localhost:3000/auth/callback`
- Sign-out: `http://localhost:3000/auth/signed-out`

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
runs. It never copies provider credentials or configures the owner's checkout.
Both env files are staged before replacement; if the second write fails, the
first is restored. `--check` reads both files without writing or printing
configuration values.

The check verifies local auth settings, matching client IDs, the staging key's
shape, cookie password length, callback origin, exported-variable consistency,
and file permissions. It does not contact WorkOS, prove that a key belongs to
the client, or check registered dashboard URLs. The owner must supply a key
from the same staging environment as the client ID.

Restart the API and Next.js after configuration; the web embeds auth mode in
its client bundle at startup/build time. For the default ports, use
`mise run dev` and `mise run web` in separate terminals. For a worktree using
other ports:

```bash
mise run dev:workos -- --client-id <owner-provided-client-id> \
  --web-origin http://localhost:3117 --api-origin http://localhost:8117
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
register personal model credentials, and verify sign-out. Existing `dev-admin`
credentials are not adopted by WorkOS login. Follow the
[foundation runbook](workos-auth-foundation.md) for account roles and auth flow.

## Verification status

The synthetic helper tests cover private writes, preserved infrastructure,
repeat setup, custom ports, env parsing, key redaction, client mismatches,
exported overrides, symlink refusal, and rollback after a partial write.
Real-provider login, callback registration, account identity and sign-out
remain live acceptance checks after the owner provisions access.
