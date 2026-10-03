---
type: runbook
title: "Runbook: WorkOS Authentication Foundation"
description: "Configure and verify the WorkOS identity adapter and browser session boundary in an isolated environment."
status: draft
timestamp: "2026-10-02T13:00:00Z"
tags: [workos, identity, sessions, security]
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-02T13:00:00Z"
  method: "Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py stops passing cli_home_root; no auth step moves."
  details: "Earlier: Attestation only (stored CLI lists, launcher, 2026-10-02): this layer adds ModelCatalog.listed_release and AgentModelCatalogRead.listed_release (openapi), and the launcher's per-release card reads, listing poll and refresh; openapi.json's new catalog field moves no auth step. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's window and openapi.json's roster fields move no auth step. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no WorkOS auth claim here moved; read against the diff. Earlier: Owner staging/local acceptance (2026-10-01): scope now records the no-key real-provider login in local-workos-setup without certifying another collaborator; historical unit evidence remains synthetic. The scope regression failed before and passed after; all 207 helper tests passed. Earlier: Standalone local setup contract (2026-10-01): corrected backend and onboarding issuer rows to the hosted client-specific issuer, public PKCE empty-key policy, eight-hour helper cookie lifetime and IPv4 upstream. Read against setup_local_workos.py; foundation contract regression red then green, 186 helper tests and five actual-runtime web tests passed, final local config check passed. Existing role/invitation behavior is unchanged. Earlier: Custom benchmarks, layer 2 fork UI (2026-09-30): run-groups-client.ts sends one source field through the same bridge origin. Earlier: Custom benchmarks layer 1 review fixes (2026-09-30): run-groups-client.ts sends one source field through the same bridge origin. Earlier: Custom benchmarks, layer 1 API (2026-09-30): re-read routers/custom_benchmarks.py, routers/forks.py and routers/authoring.py save_private_task_version for their principal dependencies. Earlier: WorkOS initiate-login URL (2026-09-30): the dashboard step adds that the application's initiate-login URL must be /auth/start, after an invite failed as missing_auth_params with it unset; read against web/src/app/auth/start/route.ts and callback/route.ts, and set live on the Staging environment. Earlier: In-process Cloud SQL (2026-09-30): the GE_API_DATABASE_URL row adds that with GE_API_CLOUD_SQL_INSTANCE set the URL names only the IAM user and database; re-read against settings.py. Earlier: Parity switches (2026-09-30): openapi.json gain the admin-only GET /health/capabilities (CapabilityReportRead, DeploymentCapabilityRead); read this note for any health or capability-report claim and found none; nothing changed. Earlier: Run-group cancel drains (2026-09-30): mapped through run-groups-client.ts; the one cancel hit is a client disconnect ending a stream; nothing changed. Earlier: Self-hosted alias quant (2026-09-30): openapi.json and runs-client.ts gain RunRead model_quantization/model_reasoning and EndpointModelRead reasoning_efforts/default_reasoning_effort; re-read the task-run batch reads section: the fields ride the same run-visibility predicate and change no WorkOS session, cookie bridge or role boundary. Attestation only. Earlier: Test template DB (2026-09-29): only the verification paragraph's test-database sentence changed, re-read against ge_api.testing.migrated_template and temporary_migrated_database (clone per test from a per-base template named by the migrations' content hash, dropped after); test_testing_isolation's added-migration test red with a constant key, green with the hash. Earlier: Sign-in required (2026-09-30): rewrote the visitor sentences in User and request flow against (app)/layout.tsx, app/page.tsx, auth-session.ts, app/auth/unverified/route.ts and api/ge/[...path]/route.ts; web vitest for those files green. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: Exact-run stage (2026-09-28): JobSubmissionRead gains stage from sandbox_stage (GET /jobs/{job_id}); web job, runs and run-group wires share one sandboxStageSchema in runs-client.ts. Read the openapi.json, runs-client.ts and run-groups-client.ts diff against this runbook: same /api/ge bridge and transport, nothing it documents changed. Attestation only, no body change. Earlier: Invite friends (2026-09-25): read against api-transport.forwardVisitorRequest and auth-config.isVisitorApiPath; the new api-transport tests fail before and pass after. Earlier: Invite friends (2026-09-25): read against workos_invitations.pending; the cursor test fails before and passes after. Earlier: Invite friends (2026-09-25): read against services/workos_invitations.py, routers/people.py, deps.get_workos_invitations and the recorded fixtures; test_people_api (30) and the People web tests green; one real Staging invitation was sent, resent and revoked to record them. Earlier: Invite friends (2026-09-25): read against auth-config.ts, auth-session.ts, api-transport.ts, app/auth/sign-in/page.tsx, app/auth/start/route.ts, (app)/layout.tsx, routers/people.py, cli.py and settings.py; web suite (1860) and API People suite green. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions layer 3b (2026-09-24): openapi.json gained reported_agent_version and agent_version_check on TrialRead; run-groups-client.ts parses harness_version on each target. Same /api/ge bridge and transport; re-read against the request flow here, nothing this runbook documents changed. Earlier: harness versions layer 3a (2026-09-24): web/src/data/run-groups-client.ts gained two optional run-group submit body fields (comparison_id, harness_versions) sent through the same /api/ge bridge and transport; re-read against the request flow here, nothing this runbook documents changed. Earlier: harness versions layer 2 (2026-09-23): config.py gained two top-level Settings fields, harness_versions_enabled (default off) and harness_version_window (default 20), for the harness version picker; re-read the settings this note documents, none of them changed. Earlier: ticket 442 (2026-09-23): openapi.json gained one nullable field on UserCredentialRead; re-read -- WorkOS auth setup unaffected. Earlier: Controlled taxonomy (2026-09-22): the shared CLI and API settings changes add an admin taxonomy backfill and a dedicated excluded OpenRouter secret; WorkOS authentication, identity mapping, cookies, and key handling are unchanged. Re-read cli.py and settings.py against this runbook. Earlier: ticket 460: openapi.json gained one new CredentialProvider enum value (deepseek); re-read against the WorkOS identity adapter and session boundary this runbook covers -- neither is touched and nothing here changed. Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- the folder routes keep viewer_owns, now decided before any bucket read; the auth session and its cookie bridge are not touched by it and nothing this runbook documents changed. Earlier: ticket 451 (2026-09-20): web/src/data/trial-stream.ts gained run-folder reads and a stored-criteria fallback, all through the same API base URL and proxy path as the existing trace reads; re-reviewed, nothing this runbook documents changed. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, the auth session and its cookie bridge is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 430: openapi.json and run-groups-client.ts gain additive read-model fields (effort/provider/credential-source/judge); merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 429: reviewed against this note after a change to a file this concept is also mapped to (user-set max concurrency for subscription-routed run groupsticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: Existing-storage compatibility: 214 focused API tests passed. Full evidence is the import default, including existing-publication evidence. Authorized legacy artifact reads use retained originals from existing storage; numeric projection is an explicit legacy opt-in. No cloud deployment, infrastructure apply or database migration performed. Prior attestation from merged main: trial-stream.ts regrade request body (judge_credential_id, env); auth paths unchanged; then as before: ticket 415: sandbox.disk_gb per-launch boot disk on jobs and run groups; then as before; then as before: launch-options layer 2: OpenAPI regenerated for agent_options and launch_options; auth surface unchanged; then as before: trial-stream: refold single-step recorded trajectories through the projection route; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Re-attested after additive self-hosted endpoint-model OpenAPI fields; WorkOS authentication contracts and behavior are unchanged. OpenAPI contract and the 5,197-test pre-push gate passed. Prior evidence: Reviewed shared Settings diff for AWS-only schema isolation; IdentitySettings validation and the local-only dev-header boundary are unchanged. Focused config regressions passed. No live WorkOS acceptance claimed. Prior evidence: Re-attested after 233c-2a build-on-demand: runner_image_builds table, executor registry, worker poller, readiness rebuild note; then as before: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed."
  status: pass
covers:
  - "infra/control-plane/dev/protected_evidence.tf"
sources:
  - resource: "scripts/setup_local_workos.py"
  - resource: "packages/ge-core/tests/test_setup_local_workos_script.py"
  - resource: "web/src/lib/workos-public-client.test.ts"
  - resource: "services/api/src/ge_api/services/cli_evidence_storage.py"
  - resource: "services/api/src/ge_api/settings.py"
  - resource: "services/api/src/ge_api/cli.py"
  - resource: "packages/ge-core/src/ge_core/adapters/oidc_identity.py"
  - resource: "services/api/src/ge_api/services/identity.py"
  - resource: "services/api/src/ge_api/services/api_keys.py"
  - resource: "packages/ge-core/src/ge_core/adapters/api_key_identity.py"
  - resource: "services/api/src/ge_api/routers/identity.py"
  - resource: "web/src/lib/auth-session.ts"
  - resource: "web/src/app/auth/unverified/route.ts"
  - resource: "web/src/app/(app)/layout.tsx"
  - resource: "web/src/proxy.ts"
  - resource: "web/src/lib/app-path.ts"
  - resource: "web/src/app/page.tsx"
  - resource: "web/src/app/auth/callback/route.ts"
  - resource: "web/src/components/app-shell.tsx"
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
bridge. It is not a production BYOK release. The local setup acceptance record
reports a successful real-provider sign-in for the owner's staging/local worktree.
Each collaborator must still verify their own invited identity and provider credentials.
Account lifecycle webhooks, stronger session revocation, owner migration, automation
tokens, production vaulting and per-run upstream isolation remain later plan units.

Local evidence on 2026-09-05: 67 focused Python tests pass, the web unit suite passed
1,276 tests before the final added auth-session tests (those subsequently passed in
focused runs), five built-app Playwright auth checks pass, Python type checking passed
over 238 source files, and the OIDC-mode Next.js build passed. These unit commands use synthetic
signing keys/sessions; the later bounded owner login is recorded in the
[local setup runbook](local-workos-setup.md). No merge or deployment claimed.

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
| `GE_IDENTITY__OIDC_ISSUER` | Exact hosted token issuer: `https://api.workos.com/user_management/<client-id>`; do not substitute the API base URL |
| `GE_IDENTITY__OIDC_AUDIENCE` | Only when the application's verified token contract supplies an audience |
| `GE_ENVIRONMENT_NAME` | The intended environment name; dev-header identity is rejected outside `local` |

The supported contributor setup uses shared Cloud SQL and existing identity mappings.
Signing in does not automatically reassign the owner's dev-user rows. Missing
repository or invalid OIDC configuration refuses startup. No backend WorkOS
administrative API key is needed merely to verify these JWTs.

The operator-only `ge-ingest gcpbatch reconcile` command constructs the Batch runner
directly, so OIDC does not require an unrelated request identity repository there.
Its cloud authority comes from impersonating the configured worker account. Synthetic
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
| `WORKOS_API_KEY` | Empty for local public PKCE; an administrative server key is owner-only |
| `WORKOS_COOKIE_PASSWORD` | Dedicated randomly generated secret of at least 32 characters |
| `NEXT_PUBLIC_WORKOS_REDIRECT_URI` | Same callback registered in the dashboard |
| `WORKOS_COOKIE_MAX_AGE` | Explicit reviewed lifetime; local helper defaults to `28800` seconds (eight hours), distinct from WorkOS session/token lifetimes |

The build derives `NEXT_PUBLIC_GE_AUTH_BACKEND` from `GE_IDENTITY__BACKEND`; rebuild
when changing auth mode. Never prefix administrative keys or the cookie password with
`NEXT_PUBLIC_`. Do not paste real credentials into a test fixture or commit an env file.
Playwright was retired on 2026-09-10. Route, return-path, redaction, and proxy
header protections run in Vitest; real-provider login and browser navigation are
manual acceptance checks. See `docs/testing/frontend-audit.md` for the coverage map.

## User and request flow

Protected app layouts load account identity from `/identity/current` through a
server-held access token. Every app page needs a session (since 2026-09-30; visitors
no longer browse benchmarks): a missing session redirects to GE's sign-in page
(`/auth/sign-in`), which says access is by invitation and continues to `/auth/start`,
the route handler that starts PKCE. The root redirects to `/benchmarks`, whose
layout requires the same sign-in.
The coming-soon page links to `/auth/sign-in` without a return path. The sign-in
default, callback fallback, verified-account recovery and app logo all use
`DEFAULT_APP_PATH` (`/benchmarks`), including locally. A valid explicit local
return path keeps its pathname and query; a missing or rejected path uses Benchmarks.
Page rendering does not write cookies. When GE answers `/identity/current` with 401
for a WorkOS session, the layout redirects to `/auth/unverified`, a route handler that
re-checks the account and only then calls AuthKit's `signOut`, returning to
`/auth/signed-out?reason=unverified`; a render cannot clear cookies. The proxy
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
caching. With no session the bridge forwards nothing and answers 401 `Sign-in required`.
FastAPI still authenticates every protected call independently. Requests have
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
are cloned from a migrated `<base>_tpl_<migrations hash>` template owned by that
isolated base (rebuilt when any migration changes) and removed by the fixture.

Run the retained frontend authentication checks from the repository root:

```sh
pnpm --dir web exec vitest run \
  src/lib/auth-config.test.ts src/lib/auth-session.test.ts \
  src/lib/api-transport.test.ts src/lib/verified-identity.test.tsx \
  src/proxy.test.ts 'src/app/api/ge/[...path]/route.test.ts' \
  src/app/auth/routes.test.ts src/app/auth/signed-out/page.test.tsx
```

These tests cover configured redirects, request-derived return paths, header stripping,
origin checks, streaming, oversized requests, non-disclosing callback errors,
unauthenticated API denial and verified identity ignoring localStorage. AuthKit is
mocked at the SDK boundary. They do not prove actual PKCE/cookie issuance, forged-cookie
decoding, session refresh, or Next's assembled middleware/render/navigation behavior.
The retired browser suites provide no current release evidence.

Before enabling an invited test user, exercise the configured OIDC deployment manually:

1. Open a protected task deep link with a query string in a fresh browser session.
   Sign in through WorkOS and verify the callback returns to that exact local path.
2. Verify the configured client/issuer binding and session-cookie protections, then
   refresh the session and confirm the same account and permissions remain active.
3. Use a separate browser profile for a second account and verify private tasks,
   credentials and active jobs do not cross the account boundary. Confirm an unsigned
   request and a synthetic forged-session request cannot call protected APIs.
4. Sign out and verify the signed-out screen, denial of subsequent protected requests,
   and successful sign-in again. Already authorized work should continue.
5. Exercise a rejected callback and a spoofed return header; confirm errors disclose no
   credentials and the protected request path determines the login return destination.

Retain outcomes and deployment revision without recording tokens, cookies or login codes.
These manual checks supply the browser/provider acceptance evidence that Vitest cannot.
Before public execution, finish the remaining auth/BYOK plan gates. In particular,
saved-user-key routing, credential lifecycle races and gateway revocation are not
certified by these identity tests.

## Onboarding a collaborator (local dev server, OIDC)

This is for a collaborator running their own copy of GE on their own machine --
not a hosted deployment. They clone the repo, run the API and web dev servers
locally with `GE_IDENTITY__BACKEND=oidc` against the shared dev database, and
sign in through that local web app with their own WorkOS account.
Use the [local setup runbook](local-workos-setup.md) for public PKCE with no
administrative key and the same staging client-specific issuer as the hosted app.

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
   | `GE_API_DATABASE_URL` | The shared dev Postgres connection string (`ApiSettings.database_url`, `services/api/src/ge_api/settings.py`); with `GE_API_CLOUD_SQL_INSTANCE` set it names only the IAM user and database, and the app connects in-process |
   | `GE_IDENTITY__BACKEND` | `oidc` |
   | `GE_IDENTITY__WORKOS_CLIENT_ID` | The WorkOS test application's client ID |
   | `GE_IDENTITY__OIDC_ISSUER` | `https://api.workos.com/user_management/<client-id>`, matching the hosted staging app |

   **`web/.env.local`** (the Next.js dev server):

   | Variable | Value |
   |---|---|
   | `GE_IDENTITY__BACKEND` | `oidc` (read separately here -- see step 3 on why both copies matter) |
   | `WORKOS_CLIENT_ID` | Same application as the backend's client ID |
   | `WORKOS_API_KEY` | Empty for local public PKCE; administrative server keys stay owner-only |
   | `WORKOS_COOKIE_PASSWORD` | Dedicated base64 or URL-safe random secret, at least 32 characters |
   | `WORKOS_COOKIE_MAX_AGE` | `28800` seconds (eight hours), or a valid shorter helper-supported lifetime |
   | `NEXT_PUBLIC_WORKOS_REDIRECT_URI` | `http://localhost:3000/auth/callback` |
   | `GE_WEB_ORIGIN` | `http://localhost:3000` |
   | `GE_API_INTERNAL_URL` | `http://127.0.0.1:8001` (the `mise run dev` port and helper default) |

   The callback (`http://localhost:3000/auth/callback`) and sign-out
   (`http://localhost:3000/auth/signed-out`) URIs must already be registered on
   the WorkOS application in the dashboard, or the redirect fails closed. Its
   initiate-login URL must be the app's `/auth/start`: a sign-in WorkOS starts (an
   invite link) otherwise reaches `/auth/callback` without the `state` AuthKit checks,
   and fails as `missing_auth_params`. Leave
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

5. **The principal grants Dev.** The owner opens Settings → People and chooses
   Make dev on the friend's row, or runs:
   ```
   ge-ingest users set-role <user_id> dev
   ```
   A dev has the owner's admin reach except platform spend, invitations and role
   changes (ADR-0010); `admin` stays the owner's own account.
   This fails loudly on an unknown or inactive `user_id` rather than creating
   or reviving one -- the account must already exist from step 4 -- and prints
   the role before and after the change. It also refuses a `user_id` whose
   WorkOS identity has since been deleted and reconciled into a tombstone: the
   `users` row's `is_active` flag is untouched by that reconciliation, so the
   command checks the same principal lookup request authentication relies on,
   not just the row. Setting `contributor` or `dev` also creates the account's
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

## Per-task source builds (GE-265)

The changes to the shared `ge-ingest` CLI concern dataset-image plan/verify output:
source-built task images report `build_on_run`. The user-management commands and
WorkOS request/session boundary are unchanged by this patch. This is a source-diff
check, not additional evidence for the outstanding hosted authentication gates.

## Existing-publication evidence CLI authorization

The shared `ge-ingest cli-runs` CLI adds explicit existing-publication evidence
repair. All imports default to `full`; explicit legacy numeric policy selection
remains supported. Apply
continues to require a persisted GE administrator identity. Publication/run
selectors and projection options do not grant a role, adopt another account,
or replace WorkOS/API-key authentication or GE permission resolution.

Imports retain complete original evidence in existing object storage by default.
Authorized artifact routes expose available originals, including rich judge and
analysis diagnostics, even for older explicit numeric projections. Missing or
unavailable originals leave the retained projection readable.
Trial-artifact access continues to use the existing trial visibility predicate
and credential scrubber. A private CAS digest in host-owned import provenance
is not a capability to read arbitrary objects; the bundle digest lookup still
requires an indexed visible Task. This CLI change does not establish any new
live WorkOS-login or deployment evidence, and default CLI admission and full
snapshot policy remain unchanged.


## Retained evidence authorization

Retained originals use existing object storage by default; an optional storage
override remains available. Authorized public run routes resolve available
retained originals, including for legacy numeric imports, and fall back to their
projection when the original is unavailable. Agent access is determined by sandbox
mounts and injected credentials,
not by worker-level bucket access. No new bucket, WorkOS/session change, or
historical evidence migration is required solely to enable numeric repair imports.

## Benchmark task-run batch reads

The additive `POST /runs/by-tasks` OpenAPI contract uses the same authenticated
principal and run-visibility predicate as the existing runs list. Its bounded
per-task graded results and evaluation-configuration fields do not change the
WorkOS session, cookie bridge, API-key identity, or role-resolution boundary.

## Invitations from People (2026-09-27)

The owner invites a friend by email in Settings → People. The API's owner-only `/admin/people/invitations` routes call WorkOS through `services/workos_invitations.py` with `WORKOS_API_KEY`: send, list pending, resend and revoke. The invite token and accept URL never leave that client. A WorkOS refusal reaches the owner as a 400 with WorkOS's own message (for example `Invite has been revoked.`); a timeout, a 5xx or a rejected key is a 503 that never names the key, and an unset key is a 503 saying invitations are not configured. The client's fixtures are responses recorded from the WorkOS Staging API on 2026-09-27 (`services/api/tests/fixtures/workos_invitations`).

The pending list follows WorkOS's `after` cursor, up to ten pages of 100, so older pending invitations are not dropped.

## Custom benchmark routes (2026-09-30)

The custom benchmark routes use the existing principal dependencies. Reads under
`/custom-benchmarks` take `CurrentUser` and are scoped to the owner (an admin
excepted); creating, editing, archiving, reordering, `POST /forks` and
`POST /drafts/{id}/versions` take `Contributor`. `run-groups-client.ts` sends
either `dataset_id` or `custom_benchmark_id` through the same bridge origin, and
`openapi.json` carries the new routes. Identity, session and bridge behavior are unchanged.
