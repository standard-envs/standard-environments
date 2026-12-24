---
type: runbook
title: "Runbook: WorkOS Authentication Foundation"
description: "Configure and verify the WorkOS identity adapter and browser session boundary for hosted and local development."
status: draft
timestamp: "2026-10-12T00:14:40.253483+00:00"
tags: [workos, identity, sessions, security]
verified:
  - by: "codex/benchmark-step-manifest-review"
    at: "2026-10-12T15:20:00Z"
    details: "The retained-grading client catch now explains its existing logging boundary; no identity or bridge behavior changed."
    method: "Dependency-only: searched bridge, transport and trial-stream references and read api-transport logging; WorkOS login and the rest of this runbook were not re-verified."
    status: unknown
  - by: "claude/benchmark-create-with-tasks"
    at: "2026-10-12T00:14:40Z"
    details: "Create with tasks (2026-10-12): the custom benchmark routes section says a create carrying tasks validates their ownership against the caller."
    method: "Read the added sentence against services/custom_benchmarks.create_custom_benchmark and _owned_versions; test_a_create_whose_tasks_are_refused_leaves_no_benchmark covers a stranger's task. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T23:58:03Z"
    details: "Upload sessions PR round 2 (2026-10-11): the bridge paragraph says an upload session's file list is held to 1 MiB on the sign-in lanes too, and that the per-user upload slot also covers a session's open."
    method: "Read against web api-transport uploadBodyLimit and routers/uploads.create_upload; api-transport.test and test_upload_session_limits cover each. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T23:19:05Z"
    details: "Upload sessions PR round 1 (2026-10-11): the bridge paragraph says a session's file PUT may carry 2 GiB."
    method: "Read against web/src/lib/api-transport.ts uploadBodyLimit and MAX_SESSION_FILE_BYTES; api-transport.test covers it. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T21:45:15Z"
    details: "Upload sessions review (2026-10-11): the bridge paragraph lists PUT /uploads/{id}/files/{n} as a sixth streamed upload route and says when ge push still sends bytes through the bridge."
    method: "Read against web/src/lib/api-transport.ts (UPLOAD_PUT_ROUTES, isUpload), web/src/proxy.ts matcher and deps.upload_slot users; api-transport.test and proxy.test cover them. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T12:25:09Z"
    details: "Upload sessions (2026-10-11): the bridge paragraph says ge push now sends only its file list and finalize through the bridge."
    method: "Read the sentence against cli/_push.upload and routers/uploads.py. The rest of the note was not re-read."
    status: pass
  - by: "claude/runs-across-versions"
    at: "2026-10-12T03:55:07Z"
    details: "Attestation only (runs across versions, 2026-10-12): runs-client.ts adds the all_versions query parameter and the task_version field; GET /runs and POST /runs/by-tasks keep the same principal and visibility predicate."
    method: "Read the Benchmark task-run batch reads paragraph; the change touches no session, cookie, API-key or role code. The rest of the note was not re-read."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:37:40Z"
    details: "Attestation only (in-app plugins, 2026-10-11): no text changes; POST /analyses/launch takes a JSON body and no upload slot, and runs-client gains no auth change."
    method: "Read the upload-slot line naming /analyses; publishing an analysis still takes the slot and the launch route does not. Not re-read otherwise."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-10T23:30:41Z"
    details: "Attestation only (server credential check, 2026-10-10): services/api/openapi.json adds an optional repeatable allow query parameter to POST /bundles and POST /skill-overlays; nothing this note describes changed."
    method: "Server credential check (2026-10-10): searched the body for /bundles, skill-overlays, skill overlay, --allow, credential and ge push, and read each hit: none describes those routes' parameters or a credential check. Not re-read otherwise."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:58:20Z"
    details: "ge-analyze (2026-10-10): the bridge and proxy now also skip POST /analyses, the generic analysis upload, so the paragraph names five upload routes."
    method: "ge-analyze (2026-10-10): read the upload paragraph against UPLOAD_ROUTES in web/src/lib/api-transport.ts, the proxy matcher and proxy.test.ts."
  - by: "claude/benchmark-all-runs"
    at: "2026-10-11T12:00:00Z"
    details: "Attestation only (custom benchmark runs filter, 2026-10-11): web/src/data/runs-client.ts gained a customBenchmark query key; it lists the file as a resource but claims nothing about runs queries."
    method: "Searched this note for runs-client and run query parameters; only the resource listing names the file, and the auth headers it describes are unchanged."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Attestation only: openapi.json gained the /orgs routes; sign-in and token handling are unchanged. Adding an org member matches the stored email this runbook describes, case-insensitively."
    status: pass
  - by: "claude/regrade-judge-only-credential"
    at: "2026-10-10T22:55:00Z"
    details: "Attestation only (regrade judge-only credential, 2026-10-10): web/src/data/trial-stream.ts's retryTrialGrading now builds its refusal text with requestErrorDetail; nothing this note describes changed. Earlier: Large uploads (2026-10-10): the bridge paragraph says the proxy skips the four upload routes, because Next buffers a proxied body and passes on only its first 10 MB, and that those routes read and refresh the WorkOS session from the cookie in the route handler and pass on its refreshed or cleared session cookie. Earlier: Attestation only (repo sources, 2026-10-10): services/api/openapi.json adds the /repo-sources routes and their schemas; settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Push-capable creators and live list (2026-10-09): the Settings paragraph says only push-capable accounts create keys and the list holds live keys only. Earlier: Skill overlays PR 792 review (2026-10-09): the bridge's upload slots now cover every streamed-archive route (bundles, skill overlays, round analyses), not only POST /bundles; the sentence names them. Earlier: API-key bridge limits (2026-10-08): the bridge paragraph now says keys are recognised by shape under any prefix, names the per-key upload cap, the idle and total upload deadlines, and that the header wait starts after the body. Earlier: API-key bridge (2026-10-08): the bridge paragraph says a presented ge-sk bearer is forwarded with no session; the key section says ge auth reaches the API through the bridge. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: no note text changes; the OpenAPI changes are leaderboard and completion schemas, not identity. Earlier: Email from the token (2026-10-08): the Profiles and names section's email paragraph now says the email arrives as a signed `email` claim from the WorkOS Staging JWT template, is written to users.email by DatabasePrincipalRepository.resolve on each signed request when it differs, and that the email-sync route and services/workos_users.py are gone. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: No name in the headers (2026-10-07): the Profiles and names section says the shell and Settings headers show no name of the signed-in person and drops the Add your name link. Earlier: User profiles (2026-10-07): added the Profiles and names section (profile routes, the names lookup, the WorkOS email sync, link checks, what each audience sees) and said in the request flow that the layout's identity takes no name or email from the WorkOS session. Earlier: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): the scope section describes the hosted invite-only app and key-free local PKCE sign-in in place of the 2026-09-05 branch status; the configuration sections name the shared staging client and the two env files; the collaborator section points at CONTRIBUTING.md and keeps the Dev grant and API key steps, with the env tables and start commands now in that guide. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; runs-client.ts changed only in the type of a run's frozen model_sampling. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Docs folded into okf (2026-10-03): removed the pointer to docs/testing/frontend-audit.md, deleted with the docs/ tree. Earlier: Studio settings (2026-10-07): scope check for the additive requested load-options response and unified settings form."
    method: "Attestation only (regrade judge-only credential, 2026-10-10): searched the body for regrade, retry-grading, requestErrorDetail, error detail and credential selection; no claim rests on the changed code. Not re-read otherwise. Earlier: Large uploads (2026-10-10): read the bridge paragraph against proxy.ts's matcher, route.ts, api-transport.ts (UPLOAD_ROUTES, isUploadRoute), authkit-nextjs 4.3.2's authkit() and withAuth(), Next 16.3.8's proxy body cloning (getCloneableBody, proxyClientMaxBodySize), and their tests; posted 20 MB and 200 MB through a local next dev to a counting upstream. The rest of the runbook was not re-read. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Push-capable creators and live list (2026-10-09): read the sentences against create_api_key's Contributor gate, list_own_keys and their tests. Earlier: API-key bridge limits (2026-10-08): read the paragraph against api-transport.ts (API_KEY_SHAPE, MAX_UPLOADS_PER_KEY, the upload and header deadlines) and its tests. Earlier: API-key bridge (2026-10-08): read both passages against route.ts, api-transport.ts and their tests. The rest of the runbook was not re-read. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: read the runs/by-tasks evaluation-configuration sentence; the change touches no session, cookie, API-key or role code. The rest of the note was not re-read. Earlier: Email from the token (2026-10-08): read that paragraph against oidc_identity._email_claim and OidcIdentity.authenticate, services/identity.DatabasePrincipalRepository.resolve, the deleted route in routers/settings.py and settings/profile.tsx, and against the Staging template as previewed for one account on 2026-10-08. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: No name in the headers (2026-10-07): read that paragraph against web/src/components/app-shell.tsx and web/src/app/(app)/settings/settings-surface.tsx; the rest of the note was not re-read. Earlier: User profiles (2026-10-07): read the new section against routers/settings.py, routers/identity.py, services/profile.py, services/workos_users.py, services/workos_http.py, profile_schemas.py, dataset_leaderboard.contributor_label, api-transport.ts, app-shell.tsx and settings/profile.tsx, and the request-flow sentence against auth-session.verifiedIdentity. The rest of the note was not re-read. Earlier: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): read the scope, backend and web configuration, onboarding and review sections against CONTRIBUTING.md, .env.local.example, scripts/setup_local_workos.py, local-workos-setup.md (registered localhost ports 3000 and 3028) and a 200 from the hosted sign-in page on 2026-10-06. The 2026-10-01 dashboard change and owner sign-in are the dated record PR 604 wrote; they were not repeated. Sections after Review were not re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for sampling and reasoning; it names neither. The body was not otherwise re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Docs folded into okf (2026-10-03): attestation only: the statement the pointer followed was not re-read against code. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: OKF sweep (2026-10-02): Read the .env step and its variable table against .env.local.example and services/api/src/ge_api/settings.py. Earlier: Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py stops passing cli_home_root; no auth step moves. Earlier: Studio settings (2026-10-07): searched this body for Studio, sampling, load_options, requested_load, ModelSettings and context length; read matching passages against the settings diff. Submission and harness notes updated below; other described request, roster and outcome contracts retain their shape. This is a scoped check, not a full re-verification."
    status: pass
covers:
  - "infra/control-plane/dev/protected_evidence.tf"
  - "services/api/tests/test_blog_review_remainders.py"
  - "services/api/tests/test_blog_comment_decisions.py"
sources:
  - resource: "packages/ge-core/tests/test_config_factory.py"
  - resource: "services/api/src/ge_api/services/cli_evidence_storage.py"
  - resource: "services/api/src/ge_api/settings.py"
  - resource: "services/api/src/ge_api/cli.py"
  - resource: "packages/ge-core/src/ge_core/adapters/factory.py"
  - resource: "services/api/src/ge_api/services/identity.py"
  - resource: "services/api/src/ge_api/services/api_keys.py"
  - resource: "packages/ge-core/src/ge_core/adapters/api_key_identity.py"
  - resource: "services/api/src/ge_api/routers/identity.py"
  - resource: "web/src/lib/auth-session.ts"
  - resource: "web/src/app/(app)/layout.tsx"
  - resource: "web/src/lib/viewer-cache.tsx"
  - resource: "web/src/proxy.ts"
  - resource: "web/src/lib/app-path.ts"
  - resource: "web/src/app/page.tsx"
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
  - resource: "services/api/src/ge_api/services/blog_reviews.py"
  - resource: "services/api/src/ge_api/services/blog_comments.py"
  - resource: "web/src/app/api/blog/[...path]/route.ts"
  - resource: "web/src/lib/request-limits.ts"
related:
  - "okf/architectures/oidc-byok-vaulting.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: WorkOS Authentication Foundation

## Scope and current evidence

Since STA-1061 slice 1.13 this repository's own web signs nobody in. It has no
`/auth/*` pages, reads no AuthKit session and relays no WorkOS webhook. It serves only
the local development identity. With `GE_IDENTITY__BACKEND=oidc` its proxy, API bridge
and `/blog/draft-access` answer 503, the app layout fails, and the message says to set
`GE_IDENTITY__BACKEND=dev_header` (`SIGN_IN_UNAVAILABLE` in `web/src/lib/auth-config.ts`);
none of them falls back to the development user. The proxy's refusal covers every page and
`/health`. The bridge's covers the upload routes, which skip the proxy, and it forwards no CLI
key. The relays that skip the proxy because they bring their own token or signature (blog,
Slack, GitHub, gateway, refinement and CLI proxy) still answer.
A build that signs people in, such as the production build, supplies those pages and the
WorkOS webhook relay and replaces `web/src/proxy.ts`,
`lib/auth-session.ts`, `lib/usage-viewer.ts`, the sign-out action, the bridge and the
draft route. Everything below about OIDC mode describes that build. Since slice 1.15 the
API and worker in this repository look up no WorkOS profile, receive no webhook, call no
invitation API and run no identity sync; the same build supplies those
([identity lifecycle](workos-identity-lifecycle.md)). Since slice 1.17 they check no
WorkOS token either. That build passes its own provider to `build_services`
(`oidc_provider`), and with `GE_IDENTITY__BACKEND=oidc` and no provider the API and the
worker refuse to start (`build_identity_provider` in
`packages/ge-core/src/ge_core/adapters/factory.py`).

GE's hosted development app uses invite-only WorkOS sign-in until the Production
cutover in [ADR-0051](../adrs/adr-0051-open-self-signup.md). The existing
application is in WorkOS staging. On 2026-10-01 its dashboard was updated to
allow localhost callback and sign-out URLs on ports 3000 and 3028, preserving
the hosted defaults and initiate-login URL. New-developer local
setup uses the same client and shared database so identity mappings remain the
same. In a build that signs people in, local contributor sign-in uses the installed
AuthKit PKCE flow without a WorkOS administration API key; the owner retains invitation
and administration authority. Follow [Contributing](../../CONTRIBUTING.md#4-configure-local-workos-sign-in).

Live acceptance used the owner's staging/local worktree. On 2026-10-01 at
localhost:3028, it resolved the existing shared GE
identity through key-free PKCE with the existing Google-backed WorkOS session, loaded Settings and existing credential metadata,
and returned sign-out to localhost:3028/auth/signed-out. API readiness reported
database and object storage healthy. The client-specific issuer matched the
deployed control plane; no trial or worker execution was tested. Each collaborator must still verify their own invited identity and provider credentials. The earlier 2026-09-05 foundation tests used synthetic signing keys
and sessions; this later bounded owner login used the local setup helper,
which slice 1.17 removed. Account
lifecycle behavior is documented in [workos-identity-lifecycle](workos-identity-lifecycle.md).

That build's backend accepts only RS256 access tokens against the explicitly configured
issuer and the client-specific WorkOS signing-key endpoint. It requires subject,
session ID, issue and expiration times; configured audiences must match. GE loads
active state, role and capability grants from its own database on every resolution.
WorkOS organization roles and browser dev headers cannot grant GE permissions.

First login creates a separate minimum-privilege GE account without email-based
linking or automatic adoption of dev-user data. Since 2026-12-12 (STA-830) that first login joins
no shared [organization](../architectures/organizations.md), whatever invitations wait for its
email. Existing approved identity mappings
are honored. An inactive user fails both request authentication and worker lookup.
No migration of existing owners occurs automatically. New accounts receive a qualifying
contributor profile with zero earned standing, so first-time authors enter the qualifying
review queue. Existing mapped accounts keep their current contributor standing.

## Backend configuration

Set these in the API and worker environments for the checkout:

| Variable | Value |
|---|---|
| `GE_IDENTITY__BACKEND` | `oidc` |
| `GE_IDENTITY__WORKOS_CLIENT_ID` | The same GE staging application client ID used by the hosted app |
| `GE_IDENTITY__OIDC_ISSUER` | Exact hosted token issuer: `https://api.workos.com/user_management/<client-id>`; do not substitute the API base URL |
| `GE_IDENTITY__OIDC_AUDIENCE` | Only when the application's verified token contract supplies an audience |
| `GE_ENVIRONMENT_NAME` | The intended environment name. Development headers require an explicit `local` setting. |

The supported contributor setup uses shared Cloud SQL and existing identity mappings.
Signing in does not automatically reassign the owner's dev-user rows. This repository
has no sign-in provider, so on its own it refuses to start under `oidc` and does not check
the client ID or issuer. The build that signs people in checks both when it starts and
refuses an invalid one. No backend WorkOS
administrative API key is needed merely to verify these JWTs.

The operator-only `ge-ingest gcpbatch reconcile` command constructs the Batch runner
directly, so OIDC does not require an unrelated request identity repository there.
Its cloud authority comes from impersonating the configured worker account. Synthetic
regressions verify queue filtering, reporting and missing-configuration refusal.

The signing-key cache lasts five minutes. Refresh attempts are coalesced and limited
to one per thirty seconds per process; a newly rotated unknown key can be temporarily
refused during that cooldown. Expired cache plus unavailable JWKS fails closed. HTTP
redirects are not followed and the key response is bounded to 128 KB/50 entries.
Bearer tokens are bounded to 16,384 characters. JWKS
`kid` values, token-header `kid` values, and verified `sub` and `sid` claims must be
non-empty strings, with no separate length limit.
The OIDC principal lookup refuses a signed session ID after its WorkOS revocation is
recorded. In a build that signs people in, the WorkOS webhook and identity reconcile pass
ingest the event through the Events API. Enable `session.revoked` on the dashboard webhook for delivery
between reconcile runs. Account suspension is checked from durable state on each request.
Each revocation records its inserting transaction's start time in `created_at`; the
migration timestamps older rows at migration time and duplicate events leave
the timestamp unchanged. Restore operators must
[reconcile the current denials](cloud-sql-clone-drill.md#reconcile-session-revocations-before-a-recovered-app-accepts-traffic-sta-359)
and catch up the WorkOS feed before a recovered service accepts requests.

## WorkOS test application and web configuration

Use the existing GE staging application in the dashboard. Register an exact callback
such as `http://localhost:3117/auth/callback` and a sign-out URI of
`http://localhost:3117/auth/signed-out`. Configure the agreed login methods and session
lifetime in WorkOS; hosting the login screen does not decide those product policies.
For this example, open the browser at `http://localhost:3117`, set
`GE_WEB_ORIGIN=http://localhost:3117`, and set `NEXT_PUBLIC_WORKOS_REDIRECT_URI`
to the callback above. Keep the browser, cookie, callback, sign-out and mutation
origins on the same host; do not interchange `localhost` and `127.0.0.1`.

Keep backend configuration in the root `.env` and web configuration in
`web/.env.local`, each mode 0600. Next.js does not load the root dotenv file
automatically. Deployed configuration belongs in the deployment secret store:

| Variable | Purpose |
|---|---|
| `GE_IDENTITY__BACKEND=oidc` | Server auth selection; also set at build time |
| `GE_WEB_ORIGIN` | Required outside `local`; exact public web origin; HTTPS except loopback development |
| `GE_WEB_OPEN_SIGN_UP` | Optional boolean (`true` enables Create account on `/auth/sign-in`, `/auth/start?screen=sign-up`, and open-signup copy in People; unset or anything else defaults to `false`, keeping invite-only behavior while WorkOS `allowSignUp` enforces account creation) |
| `GE_API_INTERNAL_URL` | Required outside `local`; fixed reachable API origin; HTTPS except loopback development |
| `WORKOS_CLIENT_ID` | Same application as the backend's client ID |
| `WORKOS_API_KEY` | Empty for local public PKCE; an administrative server key is owner-only |
| `WORKOS_COOKIE_PASSWORD` | Dedicated randomly generated secret of at least 32 characters |
| `NEXT_PUBLIC_WORKOS_REDIRECT_URI` | Same callback registered in the dashboard |
| `WORKOS_COOKIE_MAX_AGE` | Set `28800` seconds (eight hours) locally. The pinned AuthKit Next.js SDK 4.6.4 falls back to 400 days when unset. The hosted override is tracked on STA-102. |

The build derives `NEXT_PUBLIC_GE_AUTH_BACKEND` from `GE_IDENTITY__BACKEND`; rebuild
when changing auth mode. Never prefix administrative keys or the cookie password with
`NEXT_PUBLIC_`. Do not paste real credentials into a test fixture or commit an env file.
Playwright was retired on 2026-09-10. Route, return-path, redaction, and proxy
header protections run in Vitest; real-provider login and browser navigation are
manual acceptance checks.

## User and request flow

An ordinary WorkOS request for an existing account resolves its principal in one database
transaction when profile recovery needs no WorkOS call. See the
[identity lifecycle runbook](workos-identity-lifecycle.md#deletion-reconciliation) for
lock order and the first-sign-in and profile-recovery paths.

One `signing_key_refresh_failed` warning records each failed signing-key fetch. It carries
the exception class, fetch time in milliseconds and whether another request was waiting.
Ordinary requests still receive 401 when signing-key discovery is unavailable.

Direct API responses for `/admin`, `/settings`, `/identity` and their descendants,
and `/health/whoami`, carry `Cache-Control: private, no-store` on every method;
the boundary retains existing `Vary` values and adds `X-Dev-User`.

Protected app layouts load account identity from `/identity/current` through a
server-held access token. That identity carries GE's stored `display_name`, populated
by a profile save or recovery of missing WorkOS names when configured. The web layout
does not copy names or email directly from the WorkOS session; the API owns recovery
and preserves saved names (see Profiles and names below). Every app page needs a session
(since 2026-09-30; visitors
no longer browse benchmarks): a missing session redirects to GE's sign-in page
(`/auth/sign-in`), which offers Continue through `/auth/start`, the route handler
that starts PKCE. When `GE_WEB_OPEN_SIGN_UP=true`, `/auth/sign-in` also offers
Create account and `/auth/start?screen=sign-up` requests WorkOS's sign-up screen;
otherwise sign-in keeps invite-only copy and `/auth/start?screen=sign-up` falls
back to sign-in. Because `GE_WEB_OPEN_SIGN_UP` defaults to `false`, this change
can merge ahead of Production cutover and activates when `ge-main-web-env` sets
`GE_WEB_OPEN_SIGN_UP=true` alongside WorkOS Production `allowSignUp: true`
(ADR-0051). When an admin destructive route returns `403`
`reauthentication_required` (STA-100), the web client sends the browser to
`/auth/sign-in?returnTo=...&reauth=1`, which forwards `reauth=1` to `/auth/start` so
`getSignInUrl` sets OIDC `maxAge: 0` (`max_age=0`) and WorkOS forces a fresh sign-in.
The root redirects to `/benchmarks`, whose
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
The proxy does not run for Next's static files, `favicon.ico`, the generated tab icon
(`/icon`) or the link-preview card (`/opengraph-image`), which crawlers fetch signed out.
Eight synthetic built-app auth checks passed on 2026-09-07, including query preservation
and spoofed internal/legacy return headers; this does not prove a real-provider login.
The callback
uses AuthKit's state/PKCE verification and returns to local setup without launching work.
Since AuthKit 4.6.4 (pinned 2026-12-15), the callback, proxy and refresh accept an access token
only with a string `sid`, a numeric `auth_time`, a `sub_profile` absent or `user` and no
`sub_type`. A cookie whose unexpired token fails that check is cleared without a refresh, so that
browser signs in again. An expired token still gets a refresh attempt, which needs a usable
refresh token, and the new token must pass the same check.
The account menu displays safe profile information and offers server-action sign-out.
WorkOS returns sign-out to the registered `/auth/signed-out` URI, which redirects
to `/` and follows the site's normal entry routing. Only `reason=unverified` shows
the account-verification recovery page there.
When `/identity/current` times out, has a transport failure (including reading its
response body), or returns 5xx, the protected layout renders role-neutral navigation
and an inline verification-unavailable notice instead of the page error boundary.
It mounts no private route content, identity provider, cache or live-read provider;
Reload rechecks the account on the current URL. There is no automatic retry. Missing
sessions and 401 keep their redirects; 403 and malformed principals still raise errors.
The `/auth/unverified` route's separate recheck still refuses to sign out on an error.
Benchmark reads start beneath the verified identity boundary, scoped by user, role and
review capability. Identity changes and sign-out clear their in-memory results; the
app's query cache is mounted under the same scope, so an identity change replaces it
with an empty one while a same-identity rerender keeps it. 401, 403 and 404 responses
also discard benchmark results. Browser data clients use the same-origin bridge and
store no credentials. See the [browser read contract](../architectures/run-outcome-classification.md#browser-benchmark-reads).

Browser data clients use `/api/ge/...` in OIDC mode. The bridge authenticates with
AuthKit, forwards only approved request headers and a server-resolved bearer token,
and preserves streamed responses. The current-account OpenAPI contract documents the
401 authentication error payload and Bearer challenge header. It strips browser identity/cookie/admin headers,
requires the configured Origin on mutations, refuses unexpected redirects and prevents
caching. With no session the bridge answers 401 `Sign-in required`, except for a request that
presents its own platform key as a bearer (`se auth`/`se push`). The bridge recognises the
SPEC 402 shape under any prefix (`<prefix>-<12 hex>.<secret>`, scheme case-insensitive), so
the web needs no copy of `GE_IDENTITY__API_KEY_PREFIX`. That key is forwarded unchanged,
without the Origin check, for FastAPI to verify; a session still wins over a key. The bridge
does not cap how many of these uploads one identity, or everyone, may have in flight, and it
does not stop a body for being idle or for how long it has been sending (STA-499, 2026-12-12).
The Node server still uses its default 300 s request timeout; `images/web/reuse-port.cjs` does not change it.
The streamed upload paths are `POST /bundles`, `/harnesses/versions`, `/mcp-catalog/servers`
(STA-473, 2026-12-05), `/docs/images`, `/docs/videos`, `/skill-overlays`,
`/rounds/{id}/analyses`, `/analyses`, `/workflows/{id}/batches` (STA-1139),
`/sandbox-setups`, `/sandbox-setups/{id}/revisions` (STA-1169), and `PUT /uploads/{id}/files/{n}`
(`/skill2env/sources/upload` left this list on 2026-11-21 with the Skill2Env tile).
`se push` no longer sends task bytes through
the bridge: only its upload session's file list, target pages and finalize pass here, and its
files go to signed storage URLs. Two cases still send bytes this way: on a local store, which signs nothing, each file is a `PUT /uploads/{id}/files/{n}`, streamed as an upload route and allowed 2 GiB, the cap on what a task unpacks to; and a task whose file list is over the 1 MiB cap below goes as one packed `POST /bundles`. The proxy skips exactly those upload paths: Next buffers the body of a
proxied request and passes on only its first 10 MB, so an upload through it arrived truncated. Their
route handler reads the WorkOS session from the cookie with AuthKit's `authkit()` instead of
`withAuth()`, and puts AuthKit's session cookie writes (refreshed or cleared, never the
sign-in verifier) on the response, sent when the upload is answered, as the proxy's were. A presented key is not verified until the API reads the body, so on
every other route its body is capped at 1 MiB (413). An upload session's file list (`POST /uploads`) is held to that 1 MiB on the sign-in lanes too. A live workflow batch may be 64 MiB in every bridge lane, the API's own limit (`MAX_LIVE_STREAM_BYTES`); the API checks its key before it reads the body. Documentation image requests have an 8 MiB plus 64 KiB multipart limit in every bridge lane and at the API. Documentation video requests have no size limit in any bridge lane or at the API. Harness and MCP server archives (`POST /harnesses/versions`, `/mcp-catalog/servers`; STA-489, 2026-12-12) have no limit on one archive's compressed size in any bridge lane or at the API, but both still unpack to at most 128 MiB and 10,000 files, saved harness versions count against their owner's 1 GiB of compressed bytes, and Cloudflare's edge limits a request body by plan. Optional sandbox setup uploads (`POST /sandbox-setups`, `/sandbox-setups/{id}/revisions`; STA-1169) likewise have no bridge body-size limit on any lane (the proxy skips them for all methods, their route handlers live in deployments that enable sandboxes, and Cloudflare's edge limits request bodies by plan). The API holds two uploads per user after
sign-in (`deps.upload_slot`) on bundle, overlay, analysis and upload session routes, including open and finalize, whichever keys
or sessions they use, so one user's self-issued keys cannot hold every upload reader on those routes (429). Harness and MCP archive pushes have no per-user limit in the API (STA-489). FastAPI still
authenticates every protected call independently. The bridge default is 256 MiB plus 1 MiB
of framing; narrower route limits apply as above. The four-minute wait for response headers
starts once the body is sent. Once headers arrive, the deadline is cleared so long streams
remain open; client disconnects still cancel the upstream response.
Protected signed downloads require their own later review. The signed provider relays have their own exact paths and API checks.

## Verification and release limits

Focused backend suites: `packages/ge-core/tests/test_config_factory.py`,
`packages/ge-core/tests/test_queue_and_identity.py`,
and worker shutdown tests (STA-107 deleted `services/api/tests/test_workos_identity.py`). None of
them needs a database: STA-107 removed the test-database fixtures. The token check's
own tests live with the build that signs people in.

Run the retained frontend authentication checks from the repository root:

```sh
(cd web && pnpm exec vitest run \
  src/lib/auth-config.test.ts src/lib/auth-session.test.ts \
  src/lib/api-transport.test.ts src/lib/verified-identity.test.tsx \
  src/lib/usage-viewer.test.ts src/proxy.test.ts \
  'src/app/api/ge/[...path]/route.test.ts' src/app/blog/draft-access/route.test.ts)
```

These tests cover safe return paths, header stripping, origin checks, streaming, oversized
requests, verified identity ignoring localStorage, the development identity and the OIDC
refusal. The callback, session bridge and sign-in page tests live with the build that signs
people in, which mocks AuthKit at the SDK boundary. None of them proves actual PKCE/cookie
issuance, forged-cookie decoding, session refresh, or Next's assembled
middleware/render/navigation behavior.
The retired browser suites provide no current release evidence.

Before enabling an invited test user, exercise the configured OIDC deployment manually:

1. Open a protected task deep link with a query string in a fresh browser session.
   Sign in through WorkOS and verify the callback returns to that exact local path.
2. Verify the configured client/issuer binding and session-cookie protections, then
   refresh the session and confirm the same account and permissions remain active.
3. Use a separate browser profile for a second account and verify private tasks,
   credentials and active jobs do not cross the account boundary. Confirm an unsigned
   request and a synthetic forged-session request cannot call protected APIs.
4. Sign out and verify the browser reaches `/auth/sign-in` through `/`; protected
   requests must be denied until signing in again. Already authorized work should continue.
5. Exercise a rejected callback and a spoofed return header; confirm errors disclose no
   credentials and the protected request path determines the login return destination.

Retain outcomes and deployment revision without recording tokens, cookies or login codes.
These manual checks supply the browser/provider acceptance evidence that Vitest cannot.
Before public execution, finish the remaining auth/BYOK plan gates. In particular,
saved-user-key routing, credential lifecycle races and gateway revocation are not
certified by these identity tests.

## Onboarding a collaborator (local dev server, OIDC)

Follow [Contributing](../../CONTRIBUTING.md) for repository access, the
`.env.local.example` developer block, GCP authentication, local WorkOS URLs and
startup verification. That guide is the onboarding checklist; the sections above
explain the authentication implementation.

First sign-in creates a contributor with zero capabilities if the shared database
does not already map that WorkOS subject. Hosted and local sign-in use the same
staging client and database, so existing mappings are reused. The owner's
`dev-admin` fixture data is not adopted automatically.

The application's initiate-login URL stays at the hosted `/auth/start`, which
lets invitation links complete PKCE through the hosted app; a sign-in WorkOS starts
anywhere else reaches `/auth/callback` without the `state` AuthKit checks and fails as
`missing_auth_params`. After accepting an
invitation, developers start local sign-in at their own web origin. Do not replace
the shared initiate-login URL with one developer's localhost address.

1. **The principal grants Dev.** The owner opens Settings → People, in a build with
   the page, and chooses Make dev on the friend's row, or runs:
   ```
   ge-ingest users set-role <user_id> dev
   ```
   A dev has the owner's admin reach except platform spend, invitations and role
   changes (ADR-0010); `admin` stays the owner's own account.
   This fails loudly on an unknown or inactive `user_id` rather than creating
   or reviving one -- the account must already exist from first sign-in -- and prints
   the role before and after the change. It also refuses a `user_id` whose
   WorkOS identity has since been deleted and reconciled into a tombstone: the
   `users` row's `is_active` flag is untouched by that reconciliation, so the
   command checks the same principal lookup request authentication relies on,
   not just the row. Setting `contributor` or `dev` also creates the account's
   `contributors` row (qualifying status) if first login never provisioned
   one, mirroring what a fresh sign-in does. Once the role commits, the
   command projects the waiting score refreshes (`drain_queued`), the role
   change's own included, so a move into or out of `admin` or `dev` updates
   that account's benchmark boards before the command exits (STA-316).

2. **Optional: issue a durable API key** for CLI or CI use under the same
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
   `<prefix>` are stored (`api_keys` table). The command sets the key up on the model
   gateway from the secret store, meter and `GE_CHEAPERINFERENCE_BYOK_ENABLED`
   settings, so it needs no sign-in provider (`credentials gc` builds the same
   gateway), and prints `warning: this key cannot call models` when that set-up
   does not complete. The key authenticates as
   `Authorization: Bearer <key>` alongside OIDC access tokens -- the request
   path checks the configured key prefix first, and only delegates to JWT
   verification when the bearer does not carry that prefix at all; a bearer
   that does carry the prefix but fails to verify is refused, never passed
   through. Key validation and the locked principal read use one transaction and one
   checkout. A cold key's optional `last_used_at` update uses a savepoint on that connection.
   It skips a locked key row and checks again for revocation and expiry before writing.
   The conditional `stamp_last_used` write limits updates to one per five-minute window.
   Use the key directly against the API:
   ```
   curl -H "Authorization: Bearer ge-sk-<prefix>.<secret>" http://localhost:8001/identity/current
   ```
   or through the site's bridge, which is how `se auth --url https://<site>/api/ge` reaches it.
   Revoke it later with:
   ```
   ge-ingest users api-key revoke <prefix>
   ```
   Idempotent and always exits 0 -- an already-revoked or unknown prefix
   prints "already revoked or unknown: `<prefix>`" rather than erroring the
   operator's script.

   Users also manage their own keys in Settings → API keys (`GET`/`POST
   /settings/api-keys`, `DELETE /settings/api-keys/{prefix}`, 2026-10-08). The
   secret is shown once at creation, then only the prefix, name and dates. These
   routes take a browser session only: a request whose bearer carries the key
   prefix is refused with 403, so a leaked key cannot make or revoke keys. A user
   makes at most 5 keys an hour (429), with no limit on how many stay live.
   Every Settings key expires: 90 days unless the user picks 1 to 365 (422
   outside that), never "never". The operator CLI keeps its
   own optional expiry above. Like that CLI, the create route refuses with 409
   on a `dev_header` deployment, whose backend never reads stored keys. Only an
   account that can push (contributor, or an admin) may create one (403 for a lab
   account), and the page hides the create form from the rest. The list shows
   live keys only. Since 2026-12-22 (STA-1138, ADR-0079), `POST /settings/api-keys`
   also accepts an optional `workflow_id` for a `trace_folders.folder_id` owned by
   the caller (404 otherwise), and `ApiKeyRead` returns `workflow_id`.
   `POST /workflows/{workflow_id}/batches` refuses any key not made for that workflow
   with 403 (STA-1139).
   Every create and revoke, here or by the operator CLI, writes an
   `api_key_events` row (`owner` or `operator`).

## Review

Author review found and corrected a server-render cookie-write failure in the SDK's
automatic login redirect. The built-app regression test now owns that behavior.
Identity mapping serializes first-login creation but avoids locking every returning
request; grants and active state are always loaded from GE. The checks above are
source/test evidence; they do not certify a developer's local WorkOS configuration.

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

This section describes a build with the People page and its routes; this repository has neither since STA-1061 slice 1.12, and no invitation client since slice 1.15.

The owner invites a friend by email in Settings → People. The API's owner-only `/admin/people/invitations` routes call WorkOS through that build's invitation client with `WORKOS_API_KEY`: send, list pending, resend and revoke. The invite token and accept URL never leave that client. A WorkOS refusal reaches the owner as a 400 with WorkOS's own message (for example `Invite has been revoked.`); a timeout, a 5xx or a rejected key is a 503 that never names the key, and an unset key is a 503 saying invitations are not configured. The client's fixtures are responses recorded from the WorkOS Staging API on 2026-09-27.

For open sign-up, a People invitation sends a sign-up link and grants no extra role.
People says sign-up is open when `GE_WEB_OPEN_SIGN_UP=true`, says access is by
invitation when unset or `false` on WorkOS deployments, and makes neither claim
for local fixtures.

The pending list follows WorkOS's `after` cursor, 100 rows a page, to the last page, so older pending invitations are not dropped. Since 2026-12-19 the client sets no page limit and no id length limit. An id must still be `invitation_` followed by letters or digits: one outside that form makes the list a 503 and a resend or revoke a 400, and a long id in that form does neither.

Since 2026-12-07 (STA-65), in a build that manages organizations (this repository does not since STA-1061 slice 1.12), `POST /organizations/{organization_id}/invitations` also requests a sign-up when the platform owner invites someone to a shared organization they own, no account that can sign in has that email and no unexpired WorkOS invitation is on file. If WorkOS says the user already exists, the organization invitation still goes through without a new People entry ([Billing organizations](../architectures/organizations.md)). A direct invitation from People still reports the refusal.

## Custom benchmark routes (2026-09-30)

The custom benchmark routes use the existing principal dependencies. Reads under
`/custom-benchmarks` take `CurrentUser` and are scoped to the owner (an admin
excepted); creating, editing, archiving, reordering, `POST /forks`, both
`/forks/{id}/update` routes (the `GET` preview included) and
`POST /drafts/{id}/versions` take `Contributor`. `run-groups-client.ts` sends
either `dataset_id` or `custom_benchmark_id` through the same bridge origin, and
`openapi.json` carries the new routes. Identity, session and bridge behavior are unchanged.

The [owned-version append route](../datasets/custom-benchmarks.md#owned-generated-tasks) also takes `Contributor` and validates task ownership against the benchmark owner. A create that carries `tasks` validates their ownership against the caller, who is the new benchmark's owner.

## Runner preparation (2026-10-01)

The execution-lane response adds backward-compatible `can_prepare=false` by default. An authenticated launcher may select a lane whose image alone needs preparation; configuration and readiness-fetch errors still block launch. Run progress also accepts `preparing_runner`. These additions do not change WorkOS sessions or the development identity header.

## Profiles and names (2026-10-07)

Every account has Settings → Profile: first name, last name, GitHub, LinkedIn and website, read and saved through `GET`/`PUT /settings/profile` on the caller's own row. A save writes `users.display_name` as the first and last name. That name is what the run groups Owner column, People, the requester of a run in Dataset imports and dataset leaderboards show. Since 2026-11-14 (#1494) it also names each reviewer in a trial's Human preference section and a run's votes, each conversation's owner in Settings → Plugins, and the author and decider on a docs suggestion and the author of a docs comment (the name stored with each). An account with no saved name reads "Unnamed" (`UNNAMED` in `person-name.tsx`, and in `services/profile.py` for API messages), and the screens named above no longer fall back to an account id as a person's label. An account a CLI import creates (`_ensure_user` in `cli.py`) gets no name, where it used to get "<id> (import)"; accounts created that way before keep that saved name, so they still read "<id> (import)". The review queue's refusal to a second reviewer names the holder by saved name, or "Unnamed", never by id; "Contributor" stays the leaderboard credit label only. Task identities (`org/name`) still show the org, which is a user id for a personal org; that is the follow-up to #1494. Since 2026-10-07 the shell header and the Settings header show no name of the signed-in person (principal: "i dont need the name to show in the navbar just on tasks people run"); the Settings header keeps the role chip, and a name is set from Settings → Profile. Since 2026-11-05 the shell also posts each signed-in pathname to the web server's `POST /api/usage/page-views`, which reads the WorkOS session `withAuth()` already holds and calls no API. That is one `page_view` log line with the WorkOS user id, never a name; `okf/architectures/gcp-control-plane.md` (Usage observability) has the rest. Roles are labelled admin, dev, contributor and lab (`roleLabel` in `web/src/lib/identity.tsx`).

`GET /identity/names` returns `user_id`, `name` and `role` for up to 100 ids to any signed-in member; inactive accounts are included and ids that are no account are left out. It returns no email and no links: those reach only the account itself (Profile) and the admin (People). Since 2026-11-30 (STA-129) the web's pages read the same names and roles over Zero (`people.names`, under the same rule, with no limit of 100) and call this route only where no replica answers ([Zero display sync](../architectures/zero-display-sync.md), Person names). The dataset leaderboard route still accepts a call with no user, but production's only way in is the web, whose bridge answers 401 without a session, so a saved name reaches signed-in members only; re-opening visitor reads would make saved names public. A leaderboard credit for an account with no saved name reads "Contributor".

First and last name are required when saving Profile; GitHub, LinkedIn and website are optional, and a link that is given is still checked (below). Since 2026-10-15 a WorkOS account needs no profile to view: every read (`GET`, `HEAD`, `OPTIONS`) answers, through a browser session or an API key, on required and optional-user routes alike. A write (`POST`, `PUT`, `PATCH`, `DELETE`) from an account without both names is refused with 403, "Add your first and last name in Settings → Profile to contribute."; `PUT /settings/profile` stays open, since saving is how the profile completes. A read sent as POST only to carry a long id list counts as a read: `_READ_POSTS` in `deps.py` lists them (`POST /runs/by-tasks` and `POST /custom-benchmarks/match`). So does `POST /agents/reprobe` (STA-224), which only asks for a re-probe of the caller's own stale public endpoints, so an account without a profile that may read the roster may also ask for it. `profile_complete` means both names are saved, so the names WorkOS supplies complete it on their own. The authenticated layout (`profile-gate.tsx`) always shows the requested page, with a banner linking to Settings → Profile while `profile_complete` is false. From 2026-10-14 to 2026-10-15 LinkedIn was also required and an incomplete account saw only the Profile form (PR #933). Already queued work is not blocked. Local `dev_header` fixtures are exempt from the entry gate, and People explicitly labels development sign-in and links to Profile.

Email is never typed, and only a verified email (`email_verified` literally `true`) reaches `users.email` on new writes (pre-existing rows are updated on the next verified token or WorkOS lookup, with no backfill migration). A signed access token's `email` claim remains the primary source when `email_verified` is `true`, which requires the WorkOS Production and Staging JWT templates to include `"email_verified": {{user.email_verified}}` alongside `isEmailVerificationRequired = true`. In a build that signs people in, with `WORKOS_API_KEY` configured, the profile source also looks up the verified subject through WorkOS User Management. This repository has neither: no profile source since STA-1061 slice 1.15 and no token check since slice 1.17. Missing or unverified token email falls back to `profile.verified_email` (`None` when WorkOS has not verified it, withholding or clearing `users.email`) only if the stored email still matches the value read before the lookup, preserving concurrent signed-token updates and existing stored emails when a token carries no `email_verified` claim yet. Missing first and last names are filled without replacing saved names or a saved display name. A lookup runs only while email or a name is missing from the saved account (a signed email claim also supplies email), or when an account accepts or declines an organization invitation. Accepting and declining read `email_verified` and write no profile field. The database holds recovered fields and an atomic per-identity `profile_lookup_at` claim: empty names and failed requests wait five minutes before retrying, including across API processes. The claim commits before HTTP I/O, so unrelated identities and simultaneous requests do not wait on an upstream lookup. Signed email is saved in that first transaction; a second write transaction opens only when WorkOS returns a profile. No process-local profile cache is used. Each lookup validates the exact provider and returned subject and has a two-second total deadline. Together with the five-second cold JWKS deadline, that leaves three seconds for database and HTTP overhead within the web identity request’s ten-second timeout. An unavailable lookup preserves stored fields and does not prevent sign-in; profile completion still applies. No profile lookup runs for development fixture authentication, and opening People triggers none. An account that sends no OIDC request is filled by that build's identity sync instead, under the same cooldown and write rules (`recover_missing_profiles`). People shows "no WorkOS account" in place of "no email" for an account with no `identities` row (the row's `has_identity`), such as the `dev-contributor` fixture the dev-header backend signs in as or an account a CLI import created with `_ensure_user`. An account with an identity and no email still shows "no email". The API key must belong to the configured WorkOS environment. Without it, signed email claims still work and users enter missing names themselves.

WorkOS supplies email and optional first and last names; its standard user record has no LinkedIn field. GE keeps LinkedIn, GitHub and website in its own editable profile. Profile events are not consumed, and the deleted `POST /settings/profile/email-sync` route is not restored.

Links are checked on save. GitHub is stored as a username, LinkedIn must be an `https` link under `/in/` on `linkedin.com` or one of its subdomains, a website must be `https`, and a link containing a backslash or a control character is refused, because a browser reads those differently than the validator does. A name may be in any script and may hold the two joiners Persian and Indic names use; control, line-break and other invisible characters, bidi overrides among them, are refused. A name is not verified and two accounts may save the same one; the role label and the admin's People list tell them apart.

## Blog drafts (2026-10-21)

The public site's draft posts are visible to the admin and dev roles only, and to nobody signed out. That rule lives in `services/api/src/ge_api/services/blog_drafts.py` (`DRAFT_ROLES`). `POST /blog/draft-access` answers a signed-in admin or dev with a twelve-hour HS256 token (audience `ge-blog-drafts`, claims `sub`, `iat`, `exp`, `jti` only, no role or credential), signed with `GE_API_BLOG_DRAFT_SIGNING_SECRET`. It answers 403 for other roles and 503 when the secret is unset or shorter than 32 bytes. It is on the read-POST list, so it needs no saved profile.

The web route `/blog/draft-access` (`web/src/app/blog/draft-access/route.ts`) sits behind the proxy like any page. In a build that signs people in, it sends a signed-out browser to `/auth/start` and back. Signed in, it mints that POST itself, with the app's own Origin so the bridge's origin check passes. It then redirects to `GE_PUBLIC_SITE_ORIGIN/blog/drafts/_access` with a return path that must start with `/blog/drafts/`, and the token after the `#`, where no server or edge log records it; the Worker's page there posts the token back to itself to set the cookie. Under `dev_header` it asks as the role switcher's user and answers loopback callers only, as the API bridge does. The public-site Worker checks the token and keeps it as a cookie; `landing/README.md` ("Drafts") and the main-VM runbook describe that side.

## Blog reviews and comments (2026-10-25)

Mocked service tests in `test_blog_review_remainders.py` and `test_blog_comment_decisions.py` exercise review reads and moderation, pinned builds, paging and quota decisions. They assert the requested row identities, scoped statements, open-round and quota lock flags, and recorded lock/write order with synthetic data. They do not establish actual PostgreSQL locking, concurrent quota admission, or real credential validation.

Who may do what with draft reviews and public comments, and the code that enforces each rule:

- **Authors.** Only admins and devs (`DRAFT_ROLES`) may start rounds, manage reviewers, read every reviewer's comments, export them or delete a public comment. `get_draft_author` in `deps.py` enforces this. It accepts the `ge_drafts` token the Worker forwards as a bearer, a browser session, or a `ge-sk` key. It resolves a draft token's `sub` again through `principal_for`, so a user demoted since sign-in is refused before the token expires. Other roles get 403, and an expired or foreign token gets 401 (`test_other_roles_are_refused` (deleted in STA-107), `test_a_draft_token_is_checked_against_the_users_role_today` (deleted in STA-107), `test_an_admin_api_key_reads_a_round_and_its_export`, deleted in STA-107).
- **Reviewer links.** `blog_reviews.link_token` signs a token with the draft secret: audience `ge-blog-review`, `sub` the reviewer id, `post` the draft path, and no `exp`. Whether the token is still valid is read from the database. `reviewer_for` answers 401 when the reviewer was revoked or deleted, or when the `post` claim names another draft. A link token opens only `/blog/review/*`, and a draft token is refused there (`test_each_token_opens_only_its_own_routes` (deleted in STA-107), `test_revoke_stops_the_link_and_readding_turns_it_back_on`, deleted in STA-107).
- **What a reviewer sees and writes.** A reviewer reads only their own comments, from every round, labelled by round. They can comment only while they belong to the post's open round. The API answers 409 when the post has no open round and 403 when the reviewer was left out of it (`test_reviewers_see_only_their_own_comments_from_every_round` (deleted in STA-107), `test_only_a_member_of_the_open_round_may_comment`, deleted in STA-107).
- **Each reviewer's own copy.** A reviewer reads the draft as built when they were added. When an author starts a round or adds reviewers, the public-site Worker (`keepVersion` in `landing/worker/reviews.ts`) stores that build through the author routes `GET`/`POST /blog/reviews/versions`, `POST /blog/reviews/missing-files` and `POST /blog/reviews/files/{name}`. Each build becomes a numbered version of its draft (`blog_draft_versions`), and its files are stored once by hashed name (`blog_draft_files`). The member row records the version (`blog_review_round_members.version_id`), which must belong to the same post (400 otherwise). `/blog/review/session` returns the version number of the latest round the reviewer joined, `/blog/review/page` its page and `/blog/review/files/{name}` its files, all with the reviewer's link token (`test_each_reviewer_reads_the_version_kept_when_they_were_added` (deleted in STA-107), `test_a_new_round_moves_its_reviewers_to_its_version` (deleted in STA-107), `test_versions_are_numbered_per_post_and_a_build_is_kept_once` (deleted in STA-107), `test_build_files_are_stored_once_and_read_back_by_a_reviewer`, deleted in STA-107). A share whose build cannot be stored is refused with 503 and starts no round. Members from before 2026-10-26, and builds made outside a git checkout, read the live draft.
- **Resolved comments.** Only an author resolves or reopens a comment (`POST /blog/reviews/comments/{id}/resolve` and `/reopen`; `test_only_authors_resolve_and_an_unknown_comment_is_404`, deleted in STA-107). The draft page's author view hides a resolved comment until "Show resolved" is on; the reviewer still sees their own resolved comment, labelled "Resolved" with the author's note, and the export and round reader keep every comment (`test_an_author_resolves_and_reopens_a_comment`, deleted in STA-107).
- **After publishing.** The draft page is gone, so the public-site Worker answers a reviewer's page with the published notice and a save with 410 (`landing/worker/reviews.ts`). The API is not told about the publish. A raw link token sent straight to the bridge can still add a comment to the last round. Its `source_sha256` is whatever the caller sent, so only the comment's `created_at`, set by the API, shows it came after the publish.
- **Public comments.** Anyone reads `/blog/comments` with no credential. On the public site the Worker passes a read on only for a post page this build publishes (404 otherwise), so a renamed or unpublished post's comments stop showing there while their rows stay in the database. Anyone may post from a published post's page, but the API stores a comment only with a token the public-site Worker signs after finding that post's built page (`blog_comments.signed_post`). The token uses issuer `ge-blog-worker`, audience `ge-blog-comment-v2` and the draft secret, names the post and lasts 60 seconds; old Worker tokens use `ge-blog-comment` and are rejected by the new API. Without one the API answers 401, with one for another post 403, and 503 while the secret is unset. A caller who reaches `/api/blog/comments` directly therefore cannot plant a comment under a draft's future URL. The API also takes only published post paths with no dot segment, percent escape, backslash or control character (400 otherwise). The Worker refuses the same paths (404), and refuses any post whose URL-parsed page differs from the post it would sign. Both reserve route names at the blog root but allow `notes`, `drafts` and `topics` as slugs under `/blog/notes/`. An admin or dev delete is permanent (`test_a_comment_without_the_sites_signature_is_refused`, `test_only_a_published_post_path_takes_comments`, `test_only_admins_and_devs_delete`).
- **Public comment limits (2026-10-30).** Only public comments use a 64 KiB streamed JSON cap at the Worker, web bridge and API (413), trimmed name/body limits of 80/5,000 characters and a 512-character post path (422). The Worker signs an HMAC of Cloudflare's client IP as the required `client` claim; absent or invalid edge identity gets 503, and an invalid v2 client claim gets 401 at the API. V2 tokens require the client claim; the new API rejects old v1 tokens that lack it. The old API rejects v2, so posting is temporarily unavailable when the Worker and API run different versions during deployment or rollback; reads remain available and typed text is retained. Before either upgrade, the old Worker and API keep their previous behavior. Raw IPs are never stored or forwarded. Cloud SQL `blog_comment_rates` persists five accepted writes per client across posts per ten-minute window and thirty per post per hour, with each window starting at its first accepted write. Deterministically ordered client and post transaction advisory try-locks make quota reservation, the 1,000-comment capacity check and insertion atomic across replicas while unrelated clients and posts proceed independently. A contended key gets 429 with `Retry-After: 1` without waiting; quota exhaustion gets 429 with seconds until the last exhausted window expires, and capacity gets 409 until moderation frees space. Deletion does not refund rate quotas; successful writes attempt a nonblocking cleanup of at most 100 expired windows. Public and moderation pages explicitly request `limit=50` from the first read and offer Load more; paged reads cap `limit` at one hundred, with a timestamp/UUID `X-Next-Cursor` and query-relative next-page `Link` that survive deletion and both bridges. Each page also has a conservative 2 MiB serialized byte ceiling checked from at most 101 metadata rows before immutable bodies are loaded, so historical large rows shorten pages. A single row exceeding 2 MiB gets an explicit 413 naming its ID, retaining its full stored text and providing continuation to later comments; both UIs keep the notice visible after later pages load and offer a Continue action. Neither UI can display that exceptional row; inspecting it requires direct database access; legitimate old public writes were limited by the prior 1 MiB input bridge. Legacy reads with neither paging argument retain complete arrays only within 1,000 rows and a conservative 2 MiB serialized size ceiling, checked in SQL before bodies are loaded; larger arrays return 409 with a pagination instruction and first-page `Link`, never silent truncation. Existing larger threads remain reachable through explicit paging. Pre-existing threads above the count limit retain every row; paging exposes comments within the display byte bound, exceptional oversized rows require direct database inspection, and all comment IDs remain deletable through the author API. Failed posts keep the visitor's text, and list updates retain posting results alongside load errors and oversized-comment notices. The public empty-state notice appears only after a successful terminal page confirms no comments, stays hidden during loading or fetch failure, and never labels a skipped oversized comment as an empty thread. Shared addresses share a quota, address rotation can evade the client quota, and rotating the draft secret changes client identities; aggregate post rate and capacity still apply. Unit tests supply synthetic edge identities; local preview has no bypass. Draft review and author workflows retain their own limits (`test_parallel_transactions_cannot_overrun_client_post_or_capacity_limits`, `test_preexisting_comments_above_the_cap_remain_readable_and_moderatable`, `landing/tests/comments.test.mjs`, `landing/tests/post-comments.test.mjs`, `landing/tests/reviews-index.test.mjs`).
- **Landing counts.** No longer read through the app: the API pushes the public catalog counts to a Cloudflare KV key that the public-site Worker reads ("Counts" in `landing/README.md`). `/blog/site-counts` was removed and the bridge answers 404 for it.
- **Cross-site writes.** The public-site Worker refuses a POST or DELETE to either handoff (`/blog/drafts/_access`, `/blog/drafts/_review`), a reviewer or author API call, or a POST to `/api/blog-comments` unless `Sec-Fetch-Site` is `same-origin`, or, where the header is absent, `Origin` is the site's own (`fromThisSite` in `landing/worker/reviews.ts`; `same-site` is refused, since the app host shares the site). Comment POSTs fail with 403 before the body is read or the app is called, including `no-cors` requests carrying JSON as `text/plain`, so another site cannot consume a visitor's IP quota through their browser. Nonbrowser comment clients must supply a matching `Origin` if they omit fetch metadata; headerless POSTs are refused. Direct clients can set these headers themselves, so this policy does not authenticate them or replace quotas. Reads pass. Both handoff pages send `Referrer-Policy: same-origin` so their form POST keeps its `Origin` (`landing/tests/comments.test.mjs`).
- **Exports.** In the CSV export a cell that starts with `=`, `+`, `-`, `@`, a tab, a carriage return or a line feed gains a leading `'`, so a spreadsheet shows reviewer text instead of running it; the JSON export is unchanged (`test_the_csv_export_defuses_spreadsheet_formulas`, deleted in STA-107).
- **The web bridge.** `/api/blog/*` (`web/src/app/api/blog/[...path]/route.ts`) is left out of the AuthKit matcher in `web/src/proxy.ts`, because the public site has no app session to carry. It forwards only the `review`, `reviews` and `comments` paths (404 for anything else) and refuses a bearer that is not shaped like a JWT with 401. It sends the caller's bearer through `forwardBearerRequest` without ambient cookies.

## WorkOS webhook relay (2026-11-07)

This repository has no WorkOS webhook relay since STA-1061 slice 1.13, and its proxy matcher exempts no WorkOS path. In a build that signs people in, `/api/workos/webhook` is left out of that build's AuthKit matcher, because WorkOS calls it with a signature and no session. It accepts POST only, refuses a body over the shared `MAX_BODY_BYTES` (256 KiB, `web/src/lib/request-limits.ts`) with 413 before the API sees any of it, and forwards the raw bytes and the `WorkOS-Signature` header, with no cookie or authorization, to the API's `/workos/webhook` (10 s deadline, redirects refused). It holds no secret, parses nothing and returns the API's status with an empty body, or 503 when the API is unreachable. The API verifies the signature, so a signed-in user's call through the bridge to that API route still needs WorkOS's signature to do anything. What the API does with a verified delivery is in [WorkOS identity lifecycle](workos-identity-lifecycle.md). `/api/slack/interactions` is left out the same way, for Slack's signed button presses (`okf/architectures/alert-triage.md`).

## Review runners relay (2026-11-15)

`/api/github/review-runners` (`web/src/app/api/github/review-runners/route.ts`) is, like Slack's, a route left out of the proxy matcher for a caller that signs its body and has no session (the matcher test pins it, and that only that exact path is exempt). It accepts POST only, refuses a body over `MAX_BODY_BYTES` with 413, and forwards the raw bytes with the `X-Hub-Signature-256` and `X-GitHub-Event` headers, and no cookie or authorization, to the API's `/github/review-runners` (10 s deadline, redirects refused). It holds no secret and returns the API's status with an empty body, or 503 when the API is unreachable. The API reads its settings from `GE_API_REVIEW_RUNNERS_*` (`settings.py`), where the key's one-line `\n` escapes are restored as the platform App's are. What a verified delivery does is in [review runners](../architectures/review-runners.md).

## Stripe webhook relay (STA-937)

This repository has no Stripe webhook relay since STA-1061 slice 1.1, and its proxy matcher exempts no Stripe path. A
build that takes Stripe's signed POST supplies the relay and names `api/stripe/webhook$` in its own matcher.
[ADR-0045](../adrs/adr-0045-stripe-prepaid-checkout.md)

## Gateway relay for a linked tailnet (STA-852)

The exact `/api/internal/gateway/tailnet` route skips AuthKit. LiteLLM has no
browser session. The web route forwards the signed operation to the fixed
internal API without cookies or browser authorization. The API checks the
gateway token and signature before it opens a private stream.

Nine POST routes under `/api/internal/refinement` skip AuthKit too: `jobs`, `notices`,
`jobs/{id}/github-token`, `jobs/{id}/finish`, `jobs/{id}/notices`, `jobs/{id}/run`,
`jobs/{id}/roles/{role}/access`, `jobs/{id}/roles/{role}/sign-in` and
`workflows/{id}/github-token`.
The refinement service and its jobs call them with a Google identity token, which
the API checks (`services/google_callers.py`). The relay passes on only these nine,
with the body, `Authorization` and the job's key, and drops cookies. The matcher
test pins them ([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)).
