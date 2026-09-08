---
type: runbook
title: "Runbook: WorkOS Authentication Foundation"
description: "Configure and verify the WorkOS identity adapter and browser session boundary in an isolated environment."
status: draft
timestamp: "2026-09-08T20:15:00Z"
tags: [workos, identity, sessions, security]
verified:
  by: "claude/ticket-402-api-keys"
  at: "2026-09-08T20:15:00Z"
  method: "source-inspection and focused pytest runs (services/api/tests/test_api_keys.py, test_cli_users.py); added the Onboarding a second admin section for ticket 402's durable API-key store and role-promotion CLI, which the rest of this runbook's evidence predates"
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

## Onboarding a second admin

The principal is not the only account that starts with real permissions. This is how
they hand a collaborator standing after WorkOS is the identity backend (ticket 402).

1. **The friend signs in through WorkOS.** First login against the `oidc` backend
   provisions a `users` row and an `identities` mapping automatically, with role
   `contributor` and zero capabilities (SPEC 7, ticket 401). No operator action is
   needed for this step; a second concurrent first login from the same subject still
   produces exactly one account.
2. **The friend shares their `user_id`.** It is visible to them at `/identity/current`
   once signed in. There is no admin console lookup yet; an operator without that can
   also match the newest row in `users` by sign-in time.
3. **The operator promotes the role:**
   ```
   ge-ingest users set-role <user_id> admin
   ```
   This fails loudly on an unknown `user_id` rather than creating one -- the account
   must already exist from step 1.
4. **Optional: issue a durable API key** for CLI or CI use under the same identity:
   ```
   ge-ingest users api-key issue <user_id> [--expires-in-days N] [--label TEXT]
   ```
   The plaintext key (`ge-sk-<prefix>.<secret>`) is printed exactly once and is not
   recoverable afterward; only a salted hash and the public `<prefix>` are stored
   (`api_keys` table). It authenticates as `Authorization: Bearer <key>` alongside
   OIDC access tokens -- the request path checks the configured key prefix first and
   falls through to JWT verification only when it does not match. This replaces the
   old `dev-header` backend's guessable `<prefix><user_id>` derivation, which never
   left `local` and stores nothing durable.
5. **Revoke when the key is no longer needed:**
   ```
   ge-ingest users api-key revoke <prefix>
   ```
   Idempotent -- revoking an already-revoked or unknown prefix reports rather than
   erroring the operator's script.

## Review

Author review found and corrected a server-render cookie-write failure in the SDK's
automatic login redirect. The built-app regression test now owns that behavior.
Identity mapping serializes first-login creation but avoids locking every returning
request; grants and active state are always loaded from GE. No independent review,
real WorkOS login or production deployment is claimed by this runbook.
