---
type: adr
title: "ADR-0010: Invite-Only Access with a Dev Role, on One Hosted VM"
description: "Friends sign in by invitation, the owner grants a dev role that stops short of platform spend, sign-in is required for every page (visitor browsing reversed 2026-09-30), and the control plane moves to one e2-medium VM."
resource: "packages/ge-core/src/ge_core/ports/identity.py"
tags:
  - adr
  - identity
  - security
  - hosting
timestamp: "2026-10-12T11:52:40.940240+00:00"
status: stable
sources:
  - "packages/ge-core/src/ge_core/ports/identity.py"
  - "services/api/src/ge_api/services/owner_key_spend.py"
  - "services/api/src/ge_api/services/user_roles.py"
  - "services/api/src/ge_api/services/workos_invitations.py"
  - "services/api/src/ge_api/deps.py"
  - "web/src/lib/auth-config.ts"
  - "web/src/lib/api-transport.ts"
  - "infra/control-plane/dev/main_vm.tf"
  - "infra/main-vm/compose.yaml"
verified:
  - by: "claude/upload-targets-lock"
    at: "2026-10-12T11:52:40Z"
    details: "Attestation only (target reads, 2026-10-12): deps.py, which this note lists as a source, gains target_slot and a shared _hold_slot (upload_slot keeps its behaviour); nothing this note describes changed."
    method: "Searched the note for upload_slot, UploadSlot, target_slot, target read, upload session, /targets and deps.py; the hits are the source list and unrelated uses of signed. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-11T00:01:37Z"
    method: "Attestation only: the operator roles moved into ge_core.ports.identity.ADMIN_ROLES, which Principal.is_admin and the org guard share; is_admin is still true for admin and dev, as line 27 states."
    status: pass
  - by: "claude/github-app-repo-sources"
    at: "2026-10-10T12:15:00Z"
    details: "Attestation only (repo sources, 2026-10-10): deps.py adds the GitHub App dependency (get_github_app, github_app_config); nothing this note describes changed. Earlier: Email from the token (2026-10-08): Attestation only: no note text changes; decision 2's People sentence (WorkOS email, 'no email' when none is stored) still holds, the email now arriving with the signed token. Earlier: User profiles (2026-10-07): decision 2's People sentence now says what People shows for each account and who may see email and links. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; platform_funded now reads the route's gateway entry to decide whether a route is self-hosted; who may spend platform keys is unchanged. Earlier: Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Local WorkOS platform-spend correction (2026-10-01): read the owner and dev-role funding claims against Principal.is_owner, platform_spend.py and its callers; local OIDC requires the owner, while local dev-header fixtures retain the exemption. Seven policy/HTTP regressions failed before the fix; the full policy/jobs API suites passed 229 tests after it. Earlier: Attestation only (parity lane C, 2026-09-30): deps.py get_model_catalogs now passes cli_home_root to build_model_catalog_service; re-read the identity and invite gates this ADR cites in deps.py, unchanged. Earlier: Benchmarks default (2026-09-30): read the entry routes, app shell and return-path tests against the amended user flow; 60 focused frontend tests passed, including preservation of explicit task/run links. Earlier: Sign-in required (2026-09-30): status line and decision 3 amended; read against (app)/layout.tsx, app/page.tsx, api/ge/[...path]/route.ts, auth-config.ts and api-transport.ts after isPublicPath, isVisitorApiPath and forwardVisitorRequest were removed; deps.py OptionalUser unchanged. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: Main VM layer 3 (2026-09-28): decision 4 marked superseded by ADR-0011, and the vault consequence now names the KMS vault, read against vault.tf. Earlier: Main VM layer 2 (2026-09-28): read decision 4 and the consequences against main_vm.tf, network_app.tf, infra/main-vm/compose.yaml and startup.sh, and vault.tf; the friends VM of PR 506 is now ge-dev-main. Earlier: Invite friends (2026-09-25): re-read against activities.start_workflows, JobService.allowed_lanes and service._served_environments (Studio claim_environments) after merging PR 503. Earlier: Read against identity.py, platform_spend.py, user_roles.py, routers/people.py, deps.py get_optional_user, auth-config.ts isPublicPath, api-transport.ts forwardVisitorRequest, hosted_vm.tf and compose.yaml; API, web and Terraform suites green; images built and smoke-run on beast; no hosted deployment claimed. Local WorkOS platform-spend correction (2026-10-01): read the owner and dev-role funding claims against Principal.is_owner, platform_spend.py and its callers; local OIDC requires the owner, while local dev-header fixtures retain the exemption. Seven policy/HTTP regressions failed before the fix; the full policy/jobs API suites passed 229 tests after it. Earlier: Attestation only (parity lane C, 2026-09-30): deps.py get_model_catalogs now passes cli_home_root to build_model_catalog_service; re-read the identity and invite gates this ADR cites in deps.py, unchanged. Earlier: Decision 4 and the vault consequence are amended by the main-VM plan: the VM is the e2-standard-2 main VM on hosted Temporal behind a Cloudflare tunnel, with the KMS vault; the rest of the decision stands."
    method: "Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Email from the token (2026-10-08): Attestation only: read decision 2's People sentence against PersonRead and the new resolve() email write; ports/identity.py only adds the keyword-only email argument to PrincipalRepository.resolve. The rest of the note was not re-read. Earlier: User profiles (2026-10-07): read that sentence against settings/people.tsx, people-client.ts and schemas.PersonRead; deps.py gained only get_workos_users, which no decision here names, and workos_invitations.py now sends through services/workos_http.py with the same key header, timeout, redirect rule and body cap. The rest of the note was not re-read. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; read the decision on platform spend against platform_spend.py; it names no model shape. The body was not otherwise re-read. Earlier: Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; deps.py stops passing cli_home_root; invite and spend rules are unchanged."
    status: pass
related:
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/runbooks/main-vm.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/adrs/adr-0011-main-vm-hosting.md"
depends_on:
  - "okf/runbooks/workos-auth-foundation.md"
---

# ADR-0010: Invite-Only Access with a Dev Role, on One Hosted VM

## Status

Accepted. Decision 4 is superseded by [ADR-0011](adr-0011-main-vm-hosting.md) (2026-09-28). Decision 3 is reversed for the site (principal, 2026-09-30): sign-in is required for every page. Decision 1 is superseded by [ADR-0051](adr-0051-open-self-signup.md); decision 2 stands.

## Date

2026-09-25

## Context

The owner wants to invite friends to try GE and to let the ones who contribute
work at the owner's own operator level. Until now every account was either the
owner (`admin`, the `dev-admin` fixture) or a `contributor`, and the control plane
ran on the owner's laptop. The owner's model keys fund the platform gateway, so
an operator-level friend must not be able to spend them.

## Decision

1. **Sign-in is WorkOS AuthKit, invite-only.** Email one-time code, Google and
   GitHub are enabled on the WorkOS hosted page and sign-up is off, so only an
   invitation creates an account. GE's `/auth/sign-in` is a plain page that says
   so and continues to `/auth/start`, the PKCE handoff, in a build that signs people in
   (this repository has neither since STA-1061 slice 1.13). GE still owns every role.
   When GE records a WorkOS session revocation, requests using that session are refused.
   See [WorkOS identity lifecycle](../runbooks/workos-identity-lifecycle.md#session-revocation).
2. **A `dev` role has the owner's admin reach but cannot spend the owner's keys.**
   `Principal.is_admin` is true for `admin` and `dev`; `Principal.is_owner` is
   true for `admin` only. Launching or retrying a run on the owner's keys needs
   `is_owner`, except for local `dev_header` fixtures; local OIDC has no exemption
   (`services/owner_key_spend.py`, `may_spend_owner_keys`; renamed from
   `platform_spend.py` and `may_spend_platform` in #1581). In a build with the People
   page and routes (this repository has neither since STA-1061 slice 1.12), invitations need
   `is_owner` (`deps.Owner`), and role changes (`PUT /admin/people/{user_id}/role`)
   require `deps.FreshOwner` (OIDC `auth_time` within `GE_IDENTITY__ADMIN_FRESH_AUTH_SECONDS`,
   900 s default, else `403 reauthentication_required`).
   Since 2026-12-12 (STA-830) an organization's owner may invite any email to it, in a build
   with the invitation routes (this repository has none since STA-1061 slice 1.12). The 201
   is the same whether or not the email has an account, and an email a member holds is a
   409 "already a member". The platform owner's invitation also requests a WorkOS
   sign-up if no account that can sign in has the email and no unexpired sign-up
   invitation is on file. If WorkOS says the user already exists, the organization
   invitation stands without a new sign-up. Nobody joins until they accept ([Billing organizations](../architectures/organizations.md)).
   In a build with the page, People in Settings sends, resends and revokes WorkOS
   invitations and moves accounts only between `contributor` and `dev`. People and
   `users set-role`, which this repository keeps, lock
   the account key and linked identities, take the board key lock, then reload
   the account. People checks the role it reads under those locks. A successful
   command reports that role as the previous one. Both refuse missing or inactive
   accounts and accounts with a tombstoned identity.
   Since 2026-10-07 People lists each account by its saved name ("Unnamed"
   when it has none), its WorkOS email ("no
   email" when none is stored, "no WorkOS account" when no identity maps to the
   account) and its profile links, never by account id, and labels
   the `admin` role "admin"; email and links reach only the account itself and the
   admin ([profiles](../runbooks/workos-auth-foundation.md#profiles-and-names-2026-10-07)).
3. **Visitors browse benchmarks without an account.** A request with no
   credential resolves to no principal (`deps.OptionalUser`); a bad credential is
   still 401. Only the dataset list, facets, detail and leaderboard, and runs of
   completed, graded benchmark tasks answer a visitor. The web bridge forwards a
   visitor's GET and HEAD to those reads alone (`isVisitorApiPath`), with no
   identity, and answers anything else, `/docs` and `/health` included, with 401.

   **Reversed for the site (2026-09-30).** The principal wants sign-in required:
   every app page sends a signed-out visitor to `/auth/sign-in`, the root goes to
   `/benchmarks`, and the web bridge answers a call without a session 401 and forwards
   nothing; `isPublicPath`, `isVisitorApiPath` and the visitor identity are gone.
   Benchmarks is also the default after sign-in from the coming-soon page, which
   supplies no return path; explicit task and run links keep their destination.
   The API's `OptionalUser` reads remain, reachable only through that bridge.
   **One exception (2026-11-06).** The public site's Benchmarks page shows the listed
   benchmarks to a signed-out visitor. It reads over a Zero socket with no credential,
   the query server answers that socket from the public query set alone, and the API
   and the web bridge stay closed to any call without a session
   (`okf/architectures/zero-display-sync.md`, "Signed-out reads").
   Since 2026-10-14 new and existing OIDC accounts must complete first name, last
   name and LinkedIn before entering the app. API requests enforce the same rule,
   including API keys and authenticated optional-user reads. Identity lookup and
   Profile stay available for completion; local development fixtures are exempt.
   **Amended 2026-10-15:** the principal found that too strict for an invite-only
   site. Reads need no profile, writes need a first and last name only, and LinkedIn
   is optional (`okf/runbooks/workos-auth-foundation.md`).
   **Amended 2026-10-25:** the app pages and `/api/ge` still need a session, but a
   second bridge, `/api/blog/*`, serves the public site's Worker without one. It
   forwards only the blog review and comment routes. Anyone may read public comments and post
   them from a published post's page, which the Worker signs for that post, and reviewer
   calls carry their link token
   (`okf/runbooks/workos-auth-foundation.md`, "Blog reviews and comments").
4. **The control plane runs on one e2-medium Compute Engine VM.** Compose on
   host networking runs the API, worker, orchestrator, Temporal dev server, the
   Cloud SQL Auth Proxy and a deletion-sync loop; Caddy from Debian's packages
   terminates TLS. Both images build on beast from digest-pinned bases mirrored
   in Artifact Registry. The hosted API launches trials only on `gcpbatch`
   (`RunnerSettings.allowed_lanes`).

**Superseded (2026-09-28) by [ADR-0011](adr-0011-main-vm-hosting.md).** The friends VM and
production are one machine, the e2-standard-2 `ge-dev-main` ([runbook](../runbooks/main-vm.md)). It has no external IP
and no Caddy: a Cloudflare tunnel on the host is the edge. The worker uses the hosted
Temporal server over VPC peering, the orchestrator runs on beast, and credentials are
in the KMS vault instead of the file vault on a snapshotted disk.

## Alternatives considered

- **Open sign-up.** Rejected: the site is for invited friends.
- **Cloud Run.** Rejected for cost: the worker and Temporal need always-on instances.
- **A tunnel to beast.** Rejected so the site does not depend on one box.
- **Granting `admin` to friends.** Rejected: `admin` would let them spend the
  owner's platform keys and change roles.

## Consequences

The API service dependency binds trusted Temporal publication verification to capable runner adapters.
Runner-publication signing stays on the dedicated controller described in the [worker loop](../runbooks/worker-loop.md).

- A dev sees and may cancel any user's runs, the owner's included; that is the
  admin reach this decision grants (principal, 2026-09-27). Spend stays apart:
  outside `local` a dev never retries another user's run group. A dev never
  starts a dataset pipeline or launches on platform keys unless using local
  `dev_header` fixtures. Every dev keeps their own provider credentials in
  Settings, which no one else can see or use.

- Friends' provider keys live in the KMS vault (ADR-0011), not a file vault on a disk.
- While the VM is up the laptop runs no worker or orchestrator against the shared
  database: since PR 503 two control-queue workers, or two Temporal servers,
  would both start workflows for the same job rows.
- The VM runs as the GE runtime account for the database, CAS and logs; Batch
  submission impersonates `ge-batch-worker` from that account (2026-10-02, OQ4:
  the vault key it first used is deleted).
- A dev's hosted trials run on the owner's GCP Batch compute, uncapped. The
  principal accepted that on 2026-09-27 until a pay-to-play charge covers it;
  model spend always comes from the dev's own keys.
- The fingerprint salt stays at its default because the shared database's
  stored fingerprints were made with it.
- Dataset pipelines start for the owner, except in local `dev_header` fixtures: classification
  spends the owner's taxonomy key.
- The VM has no docker worker, so gates and image builds are refused there and
  stay on the laptop stack.
