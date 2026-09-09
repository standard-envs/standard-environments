---
type: runbook
title: "Runbook: WorkOS Authentication Foundation"
description: "Configure and verify the WorkOS identity adapter and browser session boundary in an isolated environment."
status: draft
timestamp: "2026-09-09T17:24:14Z"
tags: [workos, identity, sessions, security]
verified:
  by: "claude/lane-229d-admission"
  at: "2026-09-09T17:24:14Z"
  method: "229d follow-on: deployment-wide AWS RUNNING cap (AwsBatchSettings.max_running_jobs, test_aws_running_jobs_are_capped_deployment_wide), slot ceiling evaluated before matrix expansion (test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix), disk reservation from recorded image bytes, lanesUnknown gates Run, accepts_drafts lane registry column hides draft-refusing lanes; touched governed sources re-verified by their focused suites (330 passed) and web vitest (82 passed); then as before: source-inspection and focused pytest runs (services/api/tests/test_api_keys.py, test_cli_users.py, packages/ge-core/tests/test_config.py); PR 275 review round -- corrected the collaborator onboarding section to name the real database variable (GE_API_DATABASE_URL, services/api/src/ge_api/settings.py), split its .env table across the repo-root .env (API/CLI, pydantic-settings) and web/.env.local (the separate Next.js process), and documented exactly how GE_IDENTITY__BACKEND in web/.env.local becomes NEXT_PUBLIC_GE_AUTH_BACKEND (web/next.config.ts) which web/src/lib/api-base.ts branches on to route browser data calls through /api/ge, while web/src/lib/auth-config.ts reads GE_IDENTITY__BACKEND directly at request time -- traced both call sites in source rather than guessing. Also updated the revoke and --expires-in-days steps for their now-idempotent/validated CLI behavior. No .env.example exists at the repo root or in web/ to update. The rest of this runbook's evidence predates this section; re-attested for the 402 post-merge hardening pass -- updated steps 5 and 6 for three new CLI behaviors read from source and covered by the cited focused suites plus test_identity_lifecycle.py and packages/ge-core/tests/test_config_factory.py: set-role/api-key issue now refuse a user_id whose sole WorkOS identity has been tombstoned (checked via the same principal lookup request authentication uses, since reconciliation never clears is_active), set-role to contributor now provisions a missing contributors row exactly like first login, and api-key issue now refuses outright unless GE_IDENTITY__BACKEND=oidc, since build_identity_provider (packages/ge-core/src/ge_core/adapters/factory.py) never wires the key authenticator onto dev_header ticket 403: dev identity now travels via the ge-dev-user cookie through the /api/ge bridge in both identity modes -- the browser never sends X-Dev-User directly, and every web/src/data/*.ts client dropped the dead devUserId argument this runbook's resource list already covered. Local-dev correction (2026-09-09): GE_API_INTERNAL_URL documents and defaults to http://localhost:8001, the `mise run dev` port (web/src/lib/auth-config.ts), after the bridge's 8000 default returned 502 on a fresh machine; verified by curling /api/ge through the running bridge before and after. PR 279 review: the runbook's uvicorn and curl examples now use :8001 as well, matching mise run dev; round two pins proxy discovery to the .env instance and names the real `dev` task. PR 248 (aws-batch, merged origin/main after PR 279): AWS lane beside docker and gcpbatch; this document's evidence otherwise unchanged."
  status: pass
sources:
  - resource: "services/api/src/ge_api/cli.py"
  - resource: "packages/ge-core/src/ge_core/adapters/oidc_identity.py"
  - resource: "services/api/src/ge_api/services/identity.py"
  - resource: "services/api/src/ge_api/services/api_keys.py"
  - resource: "packages/ge-core/src/ge_core/adapters/api_key_identity.py"
  - resource: "services/api/src/ge_api/routers/identity.py"
  - resource: "web/src/lib/auth-session.ts"
  - resource: "web/src/proxy.ts"
  - resource: "web/src/lib/auth-config.ts"
  - resource: "web/src/lib/api-transport.ts"
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "services/worker/src/ge_worker/main.py"
  - resource: "services/api/openapi.json"
  - resource: "web/next.config.ts"
  - resource: "web/src/data/run-groups-client.ts"
  - resource: "web/src/data/runs-client.ts"
  - resource: "web/src/data/trial-stream.ts"
  - resource: "https://workos.com/docs/authkit/sessions"
related:
  - "okf/architectures/oidc-byok-vaulting.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: WorkOS Authentication Foundation

## Scope and current evidence

This branch implements the backend identity seam and initial browser session/API
bridge. It is not a production BYOK release. WorkOS test-application configuration
and a successful real-provider sign-in have not yet been supplied/verified.
Account lifecycle webhooks, stronger session revocation, owner migration, automation
tokens, production vaulting and per-run upstream isolation remain later plan units.

Local evidence on 2026-09-05: 67 focused Python tests pass, the web unit suite passed
1,276 tests before the final added auth-session tests (those subsequently passed in
focused runs), five built-app Playwright auth checks pass, Python type checking passed
over 238 source files, and the OIDC-mode Next.js build passed. These tests use synthetic
signing keys/sessions, not a successful real WorkOS login. No merge or deployment claimed.

The backend accepts only RS256 access tokens against the explicitly configured
issuer and the client-specific WorkOS signing-key endpoint. It requires subject,
session ID, issue and expiration times; configured audiences must match. GE loads
active state, role and capability grants from its own database on every resolution.
WorkOS organization roles and browser dev headers cannot grant GE permissions.

First login creates a separate minimum-privilege GE account without email-based
linking or automatic adoption of dev-user data. Existing approved identity mappings
are honored. An inactive user fails both request authentication and worker lookup.
No migration of existing owners occurs automatically. New accounts receive a qualifying
contributor profile with zero earned standing, so first-time authors enter the qualifying
review queue. Existing mapped accounts keep their current contributor standing.

## Backend configuration

Set these in the isolated API and worker environments:

| Variable | Value |
|---|---|
| `GE_IDENTITY__BACKEND` | `oidc` |
| `GE_IDENTITY__WORKOS_CLIENT_ID` | The actual WorkOS test application's client ID |
| `GE_IDENTITY__OIDC_ISSUER` | Exact token issuer, including trailing slash when present; normally `https://api.workos.com/` |
| `GE_IDENTITY__OIDC_AUDIENCE` | Only when the application's verified token contract supplies an audience |
| `GE_ENVIRONMENT_NAME` | The intended environment name; dev-header identity is rejected outside `local` |

Use an isolated GE database, not an automatic reassignment of existing shared dev-user
rows. Missing repository or invalid OIDC configuration refuses startup. No backend
WorkOS administrative API key is needed merely to verify these JWTs.

The operator-only `ge-ingest gcpbatch reconcile` command constructs the Batch runner
directly, so OIDC does not require an unrelated request identity repository there.
Its cloud authority still comes from the configured worker credential. Synthetic
regressions verify queue filtering, reporting and missing-configuration refusal.

The signing-key cache lasts five minutes. Refresh attempts are coalesced and limited
to one per thirty seconds per process; a newly rotated unknown key can be temporarily
refused during that cooldown. Expired cache plus unavailable JWKS fails closed. HTTP
redirects are not followed and the key response is bounded to 128 KB/50 entries.
Provider-side session revocation may remain visible only after token expiry until
the lifecycle integration lands; GE account suspension is checked from durable state.

## WorkOS test application and web configuration

Use the actual dashboard to create/select a test application. Configure a callback
such as `http://localhost:3117/auth/callback` and a sign-out URI of
`http://localhost:3117/auth/signed-out`. Configure the agreed login methods and session
lifetime in WorkOS; hosting the login screen does not decide those product policies.
For this example, open the browser at `http://localhost:3117`, set
`GE_WEB_ORIGIN=http://localhost:3117`, and set `NEXT_PUBLIC_WORKOS_REDIRECT_URI`
to the callback above. Keep the browser, cookie, callback, sign-out and mutation
origins on the same host; do not interchange `localhost` and `127.0.0.1`.

Keep configuration in an ignored local environment file or deployment secret store:

| Variable | Purpose |
|---|---|
| `GE_IDENTITY__BACKEND=oidc` | Server auth selection; also set at build time |
| `GE_WEB_ORIGIN` | Required outside `local`; exact public web origin; HTTPS except loopback development |
| `GE_API_INTERNAL_URL` | Required outside `local`; fixed reachable API origin; HTTPS except loopback development |
| `WORKOS_CLIENT_ID` | Same application as the backend's client ID |
| `WORKOS_API_KEY` | Server-only test application key |
| `WORKOS_COOKIE_PASSWORD` | Dedicated randomly generated secret of at least 32 characters |
| `NEXT_PUBLIC_WORKOS_REDIRECT_URI` | Same callback registered in the dashboard |
| `WORKOS_COOKIE_MAX_AGE` | Explicit reviewed cookie lifetime in seconds; distinct from WorkOS session/token lifetimes |

The build derives `NEXT_PUBLIC_GE_AUTH_BACKEND` from `GE_IDENTITY__BACKEND`; rebuild
when changing auth mode. Never prefix administrative keys or the cookie password with
`NEXT_PUBLIC_`. Do not paste real credentials into a test fixture or commit an env file.
The included Playwright configuration uses deliberately synthetic values and cannot
complete a real WorkOS login. Do not use its cookie password outside that isolated test.

## User and request flow

Protected app layouts load account identity from `/identity/current` through a
server-held access token. Missing sessions redirect to GE's sign-in route, which
starts PKCE in a route handler; page rendering does not write cookies. The proxy
overwrites the internal `x-ge-return-to` request header with the actual pathname and
query before AuthKit forwards it; the session boundary applies `safeReturnPath` before
redirecting. Client-supplied return headers cannot replace the protected deep link.
Eight synthetic built-app auth checks passed on 2026-09-07, including query preservation
and spoofed internal/legacy return headers; this does not prove a real-provider login.
The callback
uses AuthKit's state/PKCE verification and returns to local setup without launching work.
The account menu displays safe profile information and offers server-action sign-out.

Browser data clients use `/api/ge/...` in OIDC mode. The bridge authenticates with
AuthKit, forwards only approved request headers and a server-resolved bearer token,
and preserves streamed responses. The current-account OpenAPI contract documents the
401 authentication error payload and Bearer challenge header. It strips browser identity/cookie/admin headers,
requires the configured Origin on mutations, refuses unexpected redirects and prevents
caching. FastAPI still authenticates every protected call independently. Requests have
a 128 MiB body limit and a four-minute wait for response headers. Once headers arrive,
the deadline is cleared so long streams remain open; client disconnects still cancel
the upstream response.
Protected signed downloads and provider event handling require their own later reviews.

## Verification and release limits

Focused backend suites: `packages/ge-core/tests/test_oidc_identity.py`,
`packages/ge-core/tests/test_config_factory.py`,
`packages/ge-core/tests/test_queue_and_identity.py`,
`services/api/tests/test_workos_identity.py`, and worker shutdown tests. Every test
process uses its own `GE_API_TEST_DATABASE_URL`; temporary committing-test databases
are created under that isolated base and removed by the fixture.

Browser contract tests cover header stripping, origin checks, streaming, redirects,
oversized requests, non-disclosing failures and verified identity ignoring localStorage.
`pnpm exec playwright test --config playwright.auth.config.ts` exercises the built
OIDC app with synthetic configuration: login initiation, unauthenticated API denial,
forged session headers/cookies, callback failure, and signed-out UI. It runs separately
from the dev-fixture E2E suite. Neither suite proves real WorkOS onboarding or logout.

Before enabling an invited test user, retain evidence for real sign-in, callback,
session refresh, sign-out, a second user's isolation, and correct client/issuer binding.
Before public execution, finish the remaining auth/BYOK plan gates. In particular,
saved-user-key routing, credential lifecycle races and gateway revocation are not
certified by these identity tests.

## Onboarding a collaborator (local dev server, OIDC)

This is for a collaborator running their own copy of GE on their own machine --
not a hosted deployment. They clone the repo, run the API and web dev servers
locally with `GE_IDENTITY__BACKEND=oidc` against the shared dev database, and
sign in through that local web app with their own WorkOS account.

1. **Repo access.** The principal adds the collaborator's GitHub account to the
   repository (it is private), and they clone it and install dependencies
   (`uv sync`, `pnpm install` in `web/`) as for any other checkout.

2. **`.env` values from the principal.** There is no `.env.example` checked
   into this repo to copy from (checked at the repo root and in `web/`), so
   the principal sends these directly, never through a committed file. Two
   separate processes read two separate files -- the API/CLI's `pydantic-settings`
   reads `.env` at the **repo root**; the web dev server is a distinct Next.js
   process and reads `web/.env.local` (Next never reads the repo-root `.env`):

   **Repo-root `.env`** (API and `ge-ingest`):

   | Variable | Value |
   |---|---|
   | `GE_API_DATABASE_URL` | The shared dev Postgres connection string (`ApiSettings.database_url`, `services/api/src/ge_api/settings.py`) |
   | `GE_IDENTITY__BACKEND` | `oidc` |
   | `GE_IDENTITY__WORKOS_CLIENT_ID` | The WorkOS test application's client ID |
   | `GE_IDENTITY__OIDC_ISSUER` | The token issuer, normally `https://api.workos.com/` |

   **`web/.env.local`** (the Next.js dev server):

   | Variable | Value |
   |---|---|
   | `GE_IDENTITY__BACKEND` | `oidc` (read separately here -- see step 3 on why both copies matter) |
   | `WORKOS_CLIENT_ID` | Same application as the backend's client ID |
   | `WORKOS_API_KEY` | Server-only test application key |
   | `WORKOS_COOKIE_PASSWORD` | Dedicated randomly generated secret, at least 32 characters |
   | `NEXT_PUBLIC_WORKOS_REDIRECT_URI` | `http://localhost:3000/auth/callback` |
   | `GE_WEB_ORIGIN` | `http://localhost:3000` |
   | `GE_API_INTERNAL_URL` | `http://localhost:8001` (the `mise run dev` port; also the default) |

   The callback (`http://localhost:3000/auth/callback`) and sign-out
   (`http://localhost:3000/auth/signed-out`) URIs must already be registered on
   the WorkOS application in the dashboard, or the redirect fails closed. Leave
   `GE_ENVIRONMENT_NAME` at `local` -- dev-header identity, which this stack does
   not use, is refused everywhere else, and nothing here requires changing it.

3. **Start the API and web dev servers.** From the repo root, with the `.env`
   values above in place:
   ```
   uv run uvicorn ge_api.main:app --host 127.0.0.1 --port 8001 --reload   # or: mise run dev
   ```
   and, in `web/`:
   ```
   pnpm dev
   ```
   Next's default port is 3000, matching `GE_WEB_ORIGIN` and the redirect URI
   above; the API's CORS allowlist defaults to `http://localhost:3000`, so no
   further configuration is needed for this pair.

   `GE_IDENTITY__BACKEND=oidc` in `web/.env.local` is what makes the browser
   route data calls through the authenticated `/api/ge` bridge instead of
   talking to the API directly. `web/next.config.ts` reads it once at server
   start and bakes it into the client bundle as `NEXT_PUBLIC_GE_AUTH_BACKEND`
   (`web/src/lib/api-base.ts` branches on that baked-in value, not on
   `GE_IDENTITY__BACKEND` itself, which the browser never sees); the same
   `web/.env.local` value is also read directly, at request time, by
   `web/src/lib/auth-config.ts`'s server-side route handlers. One variable,
   set once in `web/.env.local`, covers both call sites -- nothing else to set.

4. **First sign-in provisions a contributor.** The collaborator opens
   `http://localhost:3000` and signs in with their own WorkOS account. First
   login against the `oidc` backend creates a `users` row and an `identities`
   mapping automatically, with role `contributor` and zero capabilities (SPEC 7,
   ticket 401). No operator action is needed for this step.

5. **The principal promotes the role.** The collaborator's `user_id` is visible
   to them in the account menu or at `/identity/current` once signed in; they
   share it with the principal, who runs:
   ```
   ge-ingest users set-role <user_id> admin
   ```
   This fails loudly on an unknown or inactive `user_id` rather than creating
   or reviving one -- the account must already exist from step 4 -- and prints
   the role before and after the change. It also refuses a `user_id` whose
   WorkOS identity has since been deleted and reconciled into a tombstone: the
   `users` row's `is_active` flag is untouched by that reconciliation, so the
   command checks the same principal lookup request authentication relies on,
   not just the row. Promoting to `contributor` also creates the account's
   `contributors` row (qualifying status) if first login never provisioned
   one, mirroring what a fresh sign-in does.

6. **Optional: issue a durable API key** for CLI or CI use under the same
   identity (refused with the same "inactive"/deleted-identity checks as
   `set-role`, and refused entirely unless `GE_IDENTITY__BACKEND=oidc` --
   the API never accepts a key issued under `dev_header`):
   ```
   ge-ingest users api-key issue <user_id> [--expires-in-days N] [--label TEXT]
   ```
   `--expires-in-days` is validated at the command line: an integer from 1 to
   3650, or the command exits 2 with a readable error before touching the
   database. The plaintext key (`ge-sk-<prefix>.<secret>`) is printed exactly
   once and is not recoverable afterward; only a salted hash and the public
   `<prefix>` are stored (`api_keys` table). It authenticates as
   `Authorization: Bearer <key>` alongside OIDC access tokens -- the request
   path checks the configured key prefix first, and only delegates to JWT
   verification when the bearer does not carry that prefix at all; a bearer
   that does carry the prefix but fails to verify is refused, never passed
   through. A hot key's `last_used_at` health signal is updated through one
   conditional database write per five-minute window, so concurrent requests
   never race each other into more than one write. Use it directly against the API:
   ```
   curl -H "Authorization: Bearer ge-sk-<prefix>.<secret>" http://localhost:8001/identity/current
   ```
   Revoke it later with:
   ```
   ge-ingest users api-key revoke <prefix>
   ```
   Idempotent and always exits 0 -- an already-revoked or unknown prefix
   prints "already revoked or unknown: `<prefix>`" rather than erroring the
   operator's script.

## Review

Author review found and corrected a server-render cookie-write failure in the SDK's
automatic login redirect. The built-app regression test now owns that behavior.
Identity mapping serializes first-login creation but avoids locking every returning
request; grants and active state are always loaded from GE. No independent review,
real WorkOS login or production deployment is claimed by this runbook.
