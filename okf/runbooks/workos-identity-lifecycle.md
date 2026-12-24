---
type: runbook
title: "Runbook: WorkOS Identity Lifecycle Preparation"
description: "WorkOS account deletions, session revocations and explicit dry-run owner mapping."
status: draft
timestamp: "2026-10-08T18:54:43Z"
tags: [workos, identity, security, migrations]
verified:
  - by: "claude/alembic-head"
    at: "2026-10-12T10:20:00Z"
    details: "Attestation only (ALEMBIC_HEAD, 2026-10-12): schema_revision.py now names b7d2e9f4c1a6, the public_inputs migration PR 827 added last; no text here changes."
    method: "Searched the body for ALEMBIC_HEAD, schema_revision, schema revision and Alembic head: no passage names the runtime revision. Not re-read otherwise."
    status: pass
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:51:35Z"
    details: "Attestation only: gcpbatch grades a task Harbor cannot regrade in place (new job column, sandbox kwarg and handle schema 6) instead of refusing it. Nothing this note describes changes."
    method: "Attestation only: searched the body for [[steps]], multi-step, shared mode, environment_mode, sandbox columns, environment_kwargs, regrade, grader phase and schema heads; its body names no steps, verifier mode, sandbox column, regrade or schema head. Not re-read otherwise."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:00:00Z"
    details: "Attestation only (ge-analyze, 2026-10-10): db/schema_revision.py moves ALEMBIC_HEAD to e4b7c2a91d35 for the analyses targets; nothing this note describes changed."
    method: "ge-analyze (2026-10-10): searched the body for the schema head and analyses; its heads are historical apply steps, not the current head."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Attestation only: the schema head moved to the orgs migration, which adds orgs and org_members referencing users; user rows and their lifecycle are unchanged."
    status: pass
  - by: "claude/github-app-repo-sources"
    at: "2026-10-10T12:15:00Z"
    details: "Attestation only (repo sources, 2026-10-10): db/schema_revision.py moves ALEMBIC_HEAD to c6d1a8e3f027 for the two repo-source tables; nothing this note describes changed. Earlier: Self-service keys (2026-10-08): new section on the api_key_events migration and its actors. Earlier: Merge of main (#784) into round analyses (2026-10-08): both sides' stamps kept; the merge changed no note text except the schema-head sentence where named. Main: Rounds keyed by the model (2026-10-08): Attestation only: no note text changes; the schema head moves for a data-only re-key of trial and completed-round digests. Earlier: Attestation only (round analyses, 2026-10-08): this branch adds the round_analyses table and migration d7a3f19c2e40, analysis read schemas and latest_analysis_id on leaderboard rows, registers the round-analyses router, and makes task_tree's manifest reader shared without changing the task routes' behavior or messages; nothing this note describes changed. Earlier: Email from the token (2026-10-08): the key paragraph no longer lists the profile email lookup among the readers of WORKOS_API_KEY; the reconcile workload and People invitations remain. Earlier: User profiles (2026-10-07): the key paragraph names the profile email lookup as a third reader of WORKOS_API_KEY, and a new paragraph records migration b7d3f9a1c6e2 (profile columns, uq_users_email dropped, display_name cleared on accounts with an identity). Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; schema_revision.py moved to head e7a41c9d2b58, which adds reasoning columns to endpoint_models and job_gateway_routes only. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-05): no runbook text changes. Earlier: Runner policy schema (2026-10-03): readiness head advances to b95e8a0c7d21 after c81a9e20f601 for durable runner preparation and deployment/environment selection. Scope is this schema follow-up. Earlier: OKF sweep (2026-10-02): The opening scope paragraph and the reconciliation paragraph now say the deletion sync runs on the main VM as identity-sync, and that WORKOS_API_KEY is also read by the API for invitations."
    method: "Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Self-service keys (2026-10-08): read the section against the 20261008_api_key_events migration, tables/identity.ApiKeyEvent and both writers in services/api_keys.py. The rest of the note was not re-read. Earlier: Merge of main (#784) into round analyses (2026-10-08): checked the merged note holds both sides' sentences unchanged. Main: Rounds keyed by the model (2026-10-08): Attestation only: searched the note's schema-head paragraphs; none names the current head or the round tables. The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): searched the note for the schema head, leaderboard row fields, router registration and task tree reads the diff touches; it names none of them. Not re-read otherwise. Earlier: Email from the token (2026-10-08): read that paragraph against deps.py (get_workos_users removed, get_workos_invitations kept) and the deleted services/workos_users.py. The rest of the note was not re-read. Earlier: User profiles (2026-10-07): read both passages against services/workos_users.py, deps.get_workos_users, tables/identity.User and migration 20261007_user_profile_columns.py; identity_lifecycle.py is unchanged. The rest of the note was not re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for the previous head id and for either table; it names none. The body was not otherwise re-read. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-05): schema_revision.ALEMBIC_HEAD moved from 2ea34cde8901 to b980fe205c1b, a merge of two heads with no schema operations; the 2026-10-03 section names an earlier head as history and no identity table or reconciliation claim moves. Earlier: Read schema_revision.ALEMBIC_HEAD and both runner preparation migrations. Identity schema and reconciliation paths are unchanged; this attestation covers only the schema-head delta and new follow-up, not identity operations. Earlier: OKF sweep (2026-10-02): Read the opening, deletion reconciliation and scheduled reconcile sections against infra/main-vm/compose.yaml, infra/main-vm/env.example, services/api/src/ge_api/settings.py and services/api/src/ge_api/routers/people.py. Earlier: Attestation only (agy base plus --effort, 2026-10-02): the agy provider row gains effort_suffix_pattern, effort_agent_kwarg and its efforts binding, agy_model_efforts admits a tiered family's base, and the schema head moves to 2c7d9e1f3a5b; only the schema head constant moves; no identity step changes."
    status: pass
sources:
  - resource: "packages/ge-core/src/ge_core/adapters/oidc_identity.py"
  - resource: "services/api/src/ge_api/services/identity_lifecycle.py"
  - resource: "services/api/src/ge_api/services/identity.py"
  - resource: "services/api/src/ge_api/services/api_keys.py"
  - resource: "services/api/src/ge_api/db/tables/identity.py"
  - resource: "services/api/src/ge_api/db/schema_revision.py"
  - resource: "services/api/migrations/versions/20260905_0100_workos_identity_lifecycle.py"
  - resource: "services/api/migrations/versions/20260908_0100_api_keys.py"
  - resource: "services/api/migrations/versions/20260911_cheaperinference_user_byok.py"
  - resource: "services/worker/src/ge_worker/schedules.py"
  - resource: "https://workos.com/docs/events/data-syncing/webhooks"
  - resource: "https://workos.com/docs/events/data-syncing/events-api"
  - resource: "https://workos.com/docs/events/data-syncing/data-reconciliation"
  - resource: "https://workos.com/docs/authkit/reauthentication"
related:
  - "okf/runbooks/workos-auth-foundation.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: WorkOS Identity Lifecycle Preparation

This is a bounded part of PR04, not completed identity lifecycle or a production
cutover. When it landed (2026-09-05), no real WorkOS account, owner mapping, deployed
migration, or scheduler was configured; the scheduler arrived on 2026-09-25 (see
"Scheduled reconcile and its freshness"). The operator must review the mapping and
recovery procedure before use.

Since STA-1061 slice 1.15 this repository reads nothing from WorkOS except its signing
keys. It has no webhook route, Events API client, identity sync, profile lookup, invitation
client, reconcile command or owner-mapping command. A build that signs people in, such as
the production build, supplies them: its own API route, `identity_startup` and
`identity_recovery` on the control worker, and a profile source for account storage. The
sections below about them, and the class and function names in them, describe that build.

This repository keeps what every build shares: the token check (`OidcIdentity`), account
storage with its tombstone and revocation checks (`DatabasePrincipalRepository`), the
identity locks (`services/identity_lifecycle.py`), and the `identity_deletions` and
`session_revocations` tables. It writes to neither table. The `identity_event_cursors`,
`session_revocation_cursors`, `people_directory_rows`, `people_directory_state` and
`people_invitations` tables stay in the database with no Python class here.

## Deletion reconciliation

The account deletion feed requests `user.deleted`, in ascending order, from the fixed
HTTPS WorkOS endpoint with an operator-provided environment API key. Redirects fail;
responses are limited to 100 events and 1 MB, with a 10-second HTTP timeout. Validate
that this key belongs to the same WorkOS environment as the configured client ID.
No browser-accessible API key exists. The one public route is the signed webhook hint
described under "Webhook hints and catch-up".

`IdentityLifecycle.reconcile` applies one page. A PostgreSQL transaction serializes
consumers per provider, stores permanent subject tombstones, and advances the cursor
together. `IdentityLifecycle.drain` repeats it until a page holds fewer than 100 events
(`PAGE_SIZE`) or leaves the cursor where it was, so a backlog of any size applies in one
run; each page is its own transaction, so a failure between pages keeps what committed.
`WorkOSEventFeed.fetch` checks each `user.deleted` row's event id (`event_` and letters or
digits) and user id (`user_` and letters or digits) with no length limit, so a long id
is accepted instead of failing the whole page and leaving the cursor where it was.
The owner mapping file's `subject` and the profile lookup `WorkOSUsers.get` take the same
`user_` form at any length; the mapping's `user_id`, a GE id, stays at 256 characters.
A page that stores tombstones also sets `look_at` on the live plugin runs and Task QA chats
those accounts submitted, own or pay for, that this stack runs, in the same transaction, so
each stops at its next look instead of the sweep's next pass (`access_looks.mark_access_looks`).
The same transaction asks the board key rule again for each tombstoned account's own Analyze
boards and stored leaderboard pages (`store_account_board_keys`, 2026-11-30, STA-74): the
tombstone emptied the account's stored key list, which those keys are read from, so they hold
none at that commit. It reads those accounts after the tombstone insert, under the page's
subject locks, so an account a sign-in mapped to a deleted subject just before the page locked
it is included, and it makes one call for the whole page. It takes the board key lock after
the identity locks and before the tombstone insert, the order a role change uses: the insert
empties each account's stored list, whose trigger deletes the account's own key rows in that
statement, rows a key write in flight under the lock may be about to delete.
Retries are safe. An empty successful pass updates `checked_at`; a failed fetch does not
advance it.

That build's reconcile command runs one pass by hand. It drains every page
(`sync_identities`), then fills profiles. It reads `WORKOS_API_KEY`, the existing GE API database settings, and
`GE_IDENTITY__OIDC_ISSUER` / `GE_IDENTITY__WORKOS_CLIENT_ID`. Supply these through the
operator's managed environment. It never accepts an event payload from the caller.
Use a separate reconciliation workload identity. The key stays server-side: the
reconcile workload, the webhook catch-up and, in a build that sends them, People and
organization invitations read
`WORKOS_API_KEY` (`ApiSettings.workos_api_key`), and no browser request carries it. The
main worker runs one full sync at startup and folds WorkOS deletion and revocation catch-up
into `remote-lane-reconcile` (below); the People page, in a build that has it, marks
deletion sync stale after three missed intervals. After the deletions, each startup or manual pass also fills a missing email or name on
every account that can still sign in (`DatabasePrincipalRepository.recover_missing_profiles`).
It uses the sign-in lookup, cooldown and write rules, so an account does not have to sign in
again to be filled. The pass asks the repository's `ProfileSource`, which in that build is
its WorkOS client. A lookup that raises `ProfileUnavailable` releases that account's claim,
and the other accounts are still filled. The pass then stores the People snapshot and
raises the first of those errors. A failed pass logs `identity sync pass failed` at
ERROR and exits 1, which the production error alert emails (2026-10-18,
`okf/runbooks/main-vm.md` Alerts); lag alone has no alert. Initial backfill
completeness and full WorkOS state-API repair after an event-history gap remain release
work.

A tombstone prevents first-login account creation and denies later principal lookup,
including worker lookup. Final principal reads take shared identity locks, so an
in-flight deletion holding the exclusive identity lock must commit before authorization
can proceed. Reads stabilize the owner's mapping set with a key-share row lock and take
all linked shared locks in one statement. The query sorts provider and subject with
`COLLATE "C"` to match the writers' Python string order.

For an existing account, an ordinary WorkOS request reads the identity and its tombstone,
takes the locks, and reads current account status, role and capabilities in one transaction
on one checkout. This uses four SQL statements plus the commit hook for a complete profile
with unchanged email. A committed deletion of any linked identity denies the request,
including a deletion that committed while the request waited for its lock. A changed
signed email and a missing profile field can add writes. First-login insertion commits
before final principal validation to preserve lock order. A WorkOS profile lookup runs
after the claim commits, and any returned profile is stored before principal validation.

Only an ordinary request runs first-login creation (`OidcIdentity.authenticate`); a live
stream's re-check (`authenticate_for_stream`) reads the existing identity and refuses a
missing one without writing. It reads the identity and its account in one transaction
and leaves `users.email` and the profile-lookup claim as stored, so a changed email
reaches the account on the next ordinary sign-in or identity-sync pass.
Any tombstoned linked identity denies that GE account;
recovery/linking requires a separate reviewed procedure. GE's `is_active`, roles,
capabilities, owned data and mappings remain unchanged; its stored `users.permissions`
is emptied ("Stored permissions" below). Events cannot clear a local
suspension or grant privileges. Creation/profile events are deliberately not consumed,
so reordered delivery cannot resurrect a deleted subject. Ordinary logout is unrelated
to this deletion feed and does not change existing run authority.

The additive migration is `a04d1e7e9100`, following inspected head `191a1b2c3d4e`.
Apply schema before new API/worker code. Downgrade refuses to erase existing tombstones.
Retain tombstones during rollback; rolling back enforcement requires a separate security
review. This does not proactively revoke gateway keys, stop current compute, or invalidate
an already-open resource stream; those remain PR04/PR14 work.

Migration `b7d3f9a1c6e2` (2026-10-07) adds the profile columns to `users`, drops
`uq_users_email`, and clears `display_name` on every account that has an `identities`
row, so a mapped fixture label such as "Dev Admin" is not shown as a person's name.
The email is a display fact taken from a verified signed token (`email_verified` literally `true`)
or the verified subject's WorkOS user lookup (`profile.verified_email`), never a key: nothing matches accounts by it. The downgrade clears only the emails two accounts
share before it restores the constraint. Profile events are still not consumed; a changed
WorkOS email reaches `users.email` through verified signed email claims, with a user lookup
as fallback while the account has missing identity fields, on sign-in and on each identity-sync pass (writing `None` when unverified)
([profiles](../runbooks/workos-auth-foundation.md#profiles-and-names-2026-10-07)).

Migration `b38ca917f052` adds nullable `identities.profile_lookup_at` for an atomic five-minute recovery cooldown, including failed or empty WorkOS responses. Existing identities start eligible; downgrade removes only that timestamp. Apply the migration before running the updated API.

Migration 212 only advances the schema head after migration 456 and adds a partial
recent-run index for bounded task-result reads. It changes no WorkOS subject, user
mapping, session, deletion, role, or ownership behavior.

## Explicit owner mapping

Use a reviewed JSON array containing exact WorkOS subjects and existing GE owner IDs:

```json
[{"subject": "user_REVIEWED", "user_id": "existing-ge-owner-id"}]
```

Give the file to that build's owner-mapping command. Without `--apply` the command is a
dry run. With `--apply` it revalidates and inserts atomically; a conflict rolls back the
entire batch. Neither form changes data ownership, roles or active state.
No email matching, reassignment, duplicate subjects, or multiple same-provider subjects
per owner are accepted. Concurrent first login and migrations share the subject lock;
concurrent owner mappings also lock the owner. Existing identical mappings are idempotent.
The tool validates database consistency, not the human's proof of WorkOS subject ownership.
Do not infer approval from a dry-run success. No real mapping was supplied or executed.

## Fresh authentication and remaining gates

Official WorkOS reauthentication documentation specifies `auth_time` in access tokens,
updated by active authentication rather than token refresh, and authorization `max_age`.
Therefore `iat` is not a valid freshness substitute. Since 2026-12-04 (STA-100),
`OidcIdentity._authenticate` parses signed `auth_time` onto `Principal.authenticated_at`
(without falling back to `iat`), and `deps.require_fresh_auth` (`FreshAdmin` /
`FreshOwner`) enforces `GE_IDENTITY__ADMIN_FRESH_AUTH_SECONDS` (default 900 s, 15 minutes)
on OIDC destructive admin actions (`POST /admin/runs/purge`,
`DELETE /forks/{fork_task_id}/return-runs`, and, in a build that serves them,
`PUT /admin/people/{user_id}/role` and
`POST /admin/compute-usage/months/{month}/close`). Missing or stale `auth_time` and API
keys are refused with `403 {"detail": {"code": "reauthentication_required", ...}}`, which
sends the web client through `/auth/sign-in?...&reauth=1` and `/auth/start` (`maxAge: 0`),
pages that a build that signs people in supplies.
Urgent owner-authorized disable/cancel (`operator-cancel`, invitation `revoke`) and reads
or previews stay ungated. On 2026-12-04 the principal approved WorkOS MFA Required for all
non-SSO users (configured in the WorkOS dashboard by Dave; SSO MFA stays at the IdP).

Recovery assurance, fresh authentication for credential/API-key actions, credential
revocation for running compute and full state reconciliation remain follow-up work.

## Review and proof

Synthetic transport tests cover fixed endpoint/authentication/filter/cursor, malformed
payloads, redirects, failures and size bounds. PostgreSQL tests cover delete-before-login,
duplicate deliveries, worker denial, preserved local suspension/role, cursor rollback,
concurrent consumers, migration dry run, all-or-nothing conflict handling, mapping/login
races, blocking behind in-flight deletion commits and refusal to downgrade across tombstones. Evidence is local; no real-provider
or production-lifecycle certification is implied.

Local proof: 54 focused Python tests passed (36 unrelated migration tests deselected),
including schema/model comparison, full empty-schema migration round trip and one-head
check. Four existing schema-comparison warnings concern older cyclic/computed columns.
Focused mypy passed four source files; Ruff passes across the checkout.

## Per-task source builds (GE-265)

The schema readiness head advances from `a5b4c3d2e106` to `265a1b2c3d4e` for the
nullable, constrained task `runtime_image_policy` column. Apply that migration before
running the new API build. It adds no identity tables and changes no reconciliation
or owner-mapping behavior; existing lifecycle deployment gates remain outstanding.


## Runner recovery schema follow-up (2026-09-10)

The schema readiness head advanced to `98bf4c72d1a0` for provider-scoped
runner image builds; migration `63a252230ed3` (2026-09-23) drops that table
again, and is the head to apply before restarting API and workers. Identity
tables, tombstones and owner mapping retain their existing contracts.

## CheaperInference gateway-route schema follow-up (2026-09-11)

The schema readiness head advances to `c1b90f44d720`. The migration adds the
CheaperInference credential provider, the user-funded LiteLLM gateway kind, and
durable upstream-route metadata with complete non-negative input/output prices
and optional non-negative cache-read/cache-creation prices.
Apply it before the matching API and worker build. Identity tables, tombstones,
and WorkOS owner mapping are unchanged.

## Benchmark import acceptance (2026-09-28)

The schema readiness head advances to `1c2a3b4d5e6f`, a data-only migration that
moves never-reviewed `benchmark_reference` tasks from `draft` to `accepted`.
Identity tables, tombstones and owner mapping are unchanged.

## Scheduled reconcile and its freshness (2026-09-25; STA-577)

Since STA-577 the standalone `workos-identity` schedule row is retired. When both `WORKOS_API_KEY` and `GE_IDENTITY__WORKOS_CLIENT_ID` are set, the control worker of a build that signs people in runs one full sync pass at startup (with failure-only backoff, retrying when WorkOS profile recovery — releasing the failed subject's lookup claim while continuing the rest — or invitation listing fails after storing the deletion cursor with the existing list intact, or when a concurrent write moves `invitation_epoch`), and `remote-lane-reconcile` runs `workos_deletions` (`reconcile_deletions`: drains `user.deleted` and updates `people_directory_state` without touching `people_invitations`) and `workos_revocations` (`reconcile_revocations`: drains `session.revoked`) as two isolated steps right after `gateway_sync_asks` to recover any webhook WorkOS never delivered. That build registers the startup pass as `identity_startup` and the two steps as `identity_recovery`, on the control queue (STA-1056). This repository has none of its own since STA-1061 slice 1.15, so with either left unset nothing runs in its place. When either credential is unset, that build registers empty ones. `JobService.sync_workos_identities`, kept until then for histories open at the STA-577 deploy, is gone too: production last logged its row on 2026-12-07. That build's reconcile command runs the same full pass manually. A failed pass logs `identity sync pass failed` at ERROR from `worker`. The `identity-sync` compose service and its shell loop were deleted on 2026-11-07. In a build with the People page, it shows the cursor's `checked_at` and marks the sync stale when it is older than three `GE_API_IDENTITY_SYNC_INTERVAL_SECONDS` intervals (300 s default, paired with `remote-lane-reconcile`) or has never run, so a stalled sync is visible to the owner. Since 2026-12-02 (STA-217) `people_directory_state` stores that cursor and `people_invitations` stores pending invitations; an open People page flips stale once at `checked_at` plus three intervals. Since STA-256 invitation snapshot writes keep a snapshot that started later, an unversioned read does not replace a stored list, and an older non-null `checked_at` is kept. A build that registers `invitation_expiries` (STA-1057) deletes expired rows at their stored `expires_at` with no repeating reads and without bumping `invitation_epoch`; this repository has no such consumer since STA-1061 slice 1.12 and no sync or webhook since slice 1.15, so nothing here changes the list. An unconfigured directory does not treat its invitation snapshot as current. The upgrade copies the check time only when one cursor exists, and leaves the row configured. Downgrade does not mark an unchecked directory configured, because a later page read can store that same unchecked shape.

### Safe deploy order (STA-577)

Enable all six events — `session.revoked`, `user.updated`, `invitation.created`, `invitation.accepted`, `invitation.resent`, and `invitation.revoked` — on the WorkOS webhook endpoint **first** (before merging or deploying this change). Existing API instances already handle `session.revoked` and acknowledge unknown signed events cleanly, so turning all six events on first ensures no revocations, profile updates, or invitation changes are missed once `workos-identity` stops running periodically.

## Webhook hints and catch-up

WorkOS delivers subscribed events to `POST /api/workos/webhook`. The web route, which a build that signs people in supplies outside its AuthKit matcher (this repository has none since STA-1061 slice 1.13), reads the raw body, refuses one over the shared 256 KiB `MAX_BODY_BYTES` with 413, and forwards the bytes and `WorkOS-Signature` header with no cookie or authorization to the API's `POST /workos/webhook` (10 s, no redirect). It holds no secret and answers with the API's status and an empty body, or 503 when the API cannot be reached. That API route, which the same build supplies (this repository has none since slice 1.15), is not in the OpenAPI schema. It answers 404 until both `WORKOS_WEBHOOK_SECRET` and `WORKOS_API_KEY` are set, and 401 unless the header (`t=<ms>, v1=<hex>`) is the HMAC-SHA256 of `<t>.<body>` under the secret (`signature_matches`). Duplicate and reordered deliveries can trigger another authenticated WorkOS API read. Writes remain idempotent.

The signed `user.deleted` hint uses its existing process-local lock, then copies the deletion cursor onto `people_directory_state` and leaves the stored invitation list as it is. Revocation catch-up can
overlap with other deliveries. Its idempotent inserts and conditional cursor update preserve
the results of concurrent passes.
The signed `session.revoked` hint uses the application and session ID to decide when to acknowledge
the delivery. A delivery explicitly naming another application returns 200. A malformed
revocation returns 400.
The signed `user.updated` hint validates `data.id` (400 if malformed), looks up an existing non-tombstoned `Identity` (never creating or resurrecting an account), captures the pre-fetch `User.email` as `lookup_email`, fetches the authoritative user record from WorkOS (`WorkOSUsers.get(..., raise_on_error=True)`), and applies it via `apply_workos_profile(..., token_email=None, lookup_email=lookup_email)` under `identity_lock` (writing `profile.verified_email`, so an unverified email clears `User.email` to `None`). A 404 returns 200; a WorkOS outage or a concurrent email write that invalidates `lookup_email` while `User.email` still differs from `profile.verified_email` returns 503 so WorkOS retries with a fresh lookup.
The signed `invitation.created`, `invitation.accepted`, `invitation.resent`, and `invitation.revoked` hints take a snapshot token under `begin_invitation_snapshot`, fetch the authoritative pending list from `WorkOSInvitations.pending()`, and store it via `store_directory_state`. If a concurrent owner write moves `invitation_epoch` mid-fetch, `store_directory_state` drops the stale list and the webhook returns 503 so WorkOS retries; if a newer snapshot token already landed, it returns 200.
All hints write only from authenticated WorkOS API reads, never from the webhook payload. A failed catch-up logs ERROR and returns 503.
A matching revocation that has yet to appear in the feed returns 503 so WorkOS retries. Deletion and revocation events the webhook misses are recovered by `remote-lane-reconcile`'s `workos_deletions` and `workos_revocations` steps; profile filling runs at sign-in, on `user.updated` webhooks, and on the control worker's startup sync.

The signing secret is created with the endpoint in the WorkOS dashboard and stored in
`ge-main-control-plane-env` (`infra/main-vm/env.example`). That build's
tests verify a recorded Staging deletion delivery, signed with a test secret using the
WorkOS SDK.

### Session revocation

Enable `session.revoked` on the existing WorkOS webhook endpoint for delivery between reconcile
runs. Until the subscription is enabled, the worker's existing reconcile pass processes
revocations from the Events API. `IdentityLifecycle.drain_revocations` reads a separate cursor,
writes sessions for the configured client ID and sessions without a client ID, and commits the
page's revocations and cursor in one transaction. An unattributed event stores its exact session ID:
it blocks only a token with the same signed session ID. An idempotent insert preserves existing
entries and a conditional cursor update preserves a concurrent pass's progress. The provider and
session ID form the revocation table's primary key.

The server-defaulted `created_at` timestamp (STA-359) records the inserting
transaction's start time, not the provider event time. Existing rows receive
the migration time; repeated inserts keep the recorded time. After a restore,
[reapply the current revocation set](cloud-sql-clone-drill.md#reconcile-session-revocations-before-a-recovered-app-accepts-traffic-sta-359)
before opening traffic, then drain from the restored cursor rather than copying
a later cursor.

The OIDC principal query refuses a signed session ID when its revocation is visible. It checks
after acquiring the identity locks and after any WorkOS profile lookup. Streams check after
acquiring the same locks when they reauthenticate. Other sessions can still sign in.

The first-account insert, signed-email update, lookup claim and fetched-profile update each
check the provider and session ID in the write statement. A revocation committed before the
statement's PostgreSQL Read Committed snapshot prevents the write. A statement whose snapshot
predates that commit can finish with its dependent account or profile writes in the same
transaction. A signed-email update or lookup claim that sees a revocation refuses the session
immediately. A later principal query sees the revocation and refuses the session. Fetched profile
recovery also checks that the identity still maps to the account before applying it.
The hosted credential lifetimes and session-to-API-key policy are tracked on STA-102.

## User CLI model lists schema (2026-10-02)

The schema readiness head advances to `2b8d5f2a0c4e`, which adds
`user_cli_models`: one row per user and CLI holding that user's model lists and
pending listings. `user_id` references `users` ON DELETE CASCADE, since the lists
are derived from the user's own credentials and are listed again on demand.
Deletion reconciliation still never deletes a user row, so it never fires that
cascade; identity tables, tombstones and owner mapping are unchanged.

## Harness release artifacts schema (2026-10-02)

The schema readiness head advances to `2a7c4e1f9b3d`, which adds the nullable
`harness_releases.artifact` column. Identity tables, tombstones and owner mapping
are unchanged.

## Custom benchmarks schema follow-up (2026-09-30)

The schema readiness head advances to `1d9e2f3a4b5c`, which adds
`custom_benchmarks` and `custom_benchmark_tasks` and lets a run group name a
custom benchmark instead of a dataset. `custom_benchmarks.owner_id` references
`users` with RESTRICT, like `tasks.contributor_id`; deletion reconciliation
tombstones the subject and leaves owned data in place, so it never deletes a user
row that key would block. Identity tables, tombstones and owner mapping are
unchanged.

## Runner preparation schema follow-up (2026-10-03)

The schema readiness head advances to `b95e8a0c7d21`. Revision `c81a9e20f601` adds per-job runner preparation fields and the hold reason; `b95e8a0c7d21` adds deployment/environment policy selection. Apply them and restart pre-protocol evaluation workers before enabling automatic holds. The policy downgrade refuses unfinished dependent jobs, including missing-policy holds; identity tables and deletion reconciliation remain unchanged.

## API key audit (2026-10-08)

Migration `5b8e2c71d4a9` adds `api_key_events`, one row per key create or revoke with the
actor (`owner` from Settings, `operator` from `ge-ingest users api-key`). Rows cascade with
their user; a revoked key's row stays. Apply it before the API revision that serves Settings → API keys.

## Skill2Env integration (2026-10-01)

Schema head `2ea34cde8901` added the Skill2Env source, generation, lineage and sharing tables, whose foreign keys to users and tasks are RESTRICT to preserve retained owner history and publication containment. Skill2Env was removed on 2026-11-21 (#2571); its tables and restricted keys stay in place (`db/tables/skill2env.py`) for the receipts of tasks it already generated. WorkOS subject mapping and identity reconciliation are unchanged.

## Prepared display credential generation

Migration `a9e6c023d710` adds `users.display_scrub_generation`, defaulting to zero.
Credential mutations increment this indexed counter so prepared transcript readers can
reject stale scrub material without scanning the owner's run history. The counter is
internal display state; WorkOS subject mapping and deletion reconciliation keep their
existing behavior. See [prepared reads](../architectures/prepared-display-reads.md).

## Stored permissions (2026-11-28)

Migration `f3a91c7d2e58` adds `users.permissions` (a `text[]` of the keys the account
reads runs with) and `users.permissions_generation`. Statement triggers on `users`,
`identities` and `identity_deletions` (and on the two benchmark tables, see
[custom benchmarks](../datasets/custom-benchmarks.md)) rewrite the list in the writer's
own transaction, so a tombstone now changes one thing on the account row: its stored
list becomes empty and its generation rises by one, in the transaction that stores the tombstone,
and an identity that joins an already tombstoned subject empties the account it joins.
The generation rises only when the list changes, so a tombstone on an account whose list
is already empty (inactive, or tombstoned before) leaves its generation where it was.
Setting `is_active` false empties the list the same way; setting it true restores it
unless one of the account's identities is tombstoned, which keeps the list empty.
`is_active`, roles, capabilities, owned data and mappings stay as they were. The rewrite
locks the account row `FOR NO KEY UPDATE`, which does not wait on the key-share lock a
principal read holds. The deletion feed therefore takes each mapped account
`FOR KEY SHARE` before its identity locks, the order `map_owners` holds them in, and
stores a page's tombstones in one statement, so the page's accounts lock in id order.
Downgrade drops the triggers, the functions and both columns.
Since 2026-11-29 the generation is published to Zero beside `display_scrub_generation` (the list is not), and an open tab mints a fresh sync token when its own generation rises ([Zero display sync](../architectures/zero-display-sync.md)).

## QA sign-in (2026-12-11)

`dev.standardenvs.com` (`ge-dev-main`) is the sole hosted deployment and runs as production: both `ge-main-control-plane-env` and `ge-main-web-env` set `GE_ENVIRONMENT_NAME=prod` and `GE_IDENTITY__BACKEND=oidc` against the shared Cloud SQL database (`ge-dev-pg`) and real invited accounts ([ADR-0011](../adrs/adr-0011-main-vm-hosting.md)). Its AuthKit application is the **WorkOS Staging** environment (`graceful-fox-63-staging.authkit.app`), with `allowSignUp: false` and MFA required for all non-SSO users.

Because `dev.standardenvs.com` is production, automated team browser QA adds no custom auth route, no `dev_header` bypass, and no server-side session-minting endpoint. Instead, QA uses a dedicated WorkOS Staging account (`role = contributor`) through WorkOS's normal hosted login with email, password, and TOTP. A server-side staging-only route is a fallback only if WorkOS bot protection or Cloudflare Turnstile blocks hosted sign-in in a real attempt. `WORKOS_API_KEY` and `WORKOS_COOKIE_PASSWORD` stay server-only in `ge-main-web-env` and `ge-main-control-plane-env` and are never given to QA seats.

The QA account keeps the default `contributor` role (`is_admin` false, `is_owner` false; [ADR-0010](../adrs/adr-0010-invite-only-hosted-dev.md)) for least privilege. Checking the four open QA checklists as of 2026-12-11 — QA-795 (Analyze bars and public model-group boards, judge pairing cards, in-app Docs drawer), QA-673 (live Codex run `CODEX_AUTH_JSON_B64` masking and published Credentials guide), STA-801 (PR #3879 Analyze chart refactor), and STA-98-UI (PR #3878 Settings call-records deletion and guide) — confirmed none requires `dev` or `admin` (`datasets.py`, `analyze_judging.py`, `run_groups.py`, `settings.py`, `docs.py`, and `docs-targets.ts` admit `CurrentUser`). Only admin-only operations (such as editing Docs drafts, clicking `Update from repo`, or authoring public model groups) need `dev` or `admin`; if a future check requires an admin screen, run it in an owner session or grant `dev` temporarily and demote back to `contributor` afterward. Because **Settings → Credentials** is `user_id`-scoped with no `is_admin` branch (`services/api/src/ge_api/routers/settings.py`), the QA account cannot use another user's saved provider or CLI credentials; any live QA run that needs one (such as QA-673's Codex sign-in check) requires a credential saved under the QA account itself.

### One-time owner setup

1. In the WorkOS Staging dashboard, enable Email + Password sign-in while keeping `allowSignUp: false` and MFA Required for non-SSO users.
2. Create a dedicated QA user in WorkOS Staging (for example `qa-team@standardenvs.com`) with `email_verified: true`, a strong random password, and both `first_name` and `last_name` populated so writes pass `require_complete_profile` (`workos-auth-foundation.md`).
3. Enroll and verify a TOTP authenticator factor on that user (during first hosted sign-in, or via `workos.mfa.createUserAuthFactor` and `verifyChallenge`) and record its base32 TOTP seed.
4. Create GCP Secret Manager secret `ge-dev-qa-sign-in` in project `general-envs-poc-20260824` holding JSON with the three fields `{"email": "...", "password": "...", "totp_secret": "..."}`. Never commit this secret, write it to `.env` or `web/.env.local`, or place it in a team run folder.
5. Sign in once as the QA user so first-login provisioning creates its `users` and `identities` rows as `contributor`; leave its role at `contributor` (do not promote to `dev` or `admin`).
6. Optional: if live QA must launch runs using a saved provider or CLI login, sign in as the QA user and save a dedicated QA credential under **Settings → Credentials**.

### How a QA seat signs in

1. Open `https://dev.standardenvs.com/auth/sign-in` in the seat's cmux browser tab and continue to the WorkOS Staging AuthKit page (`graceful-fox-63-staging.authkit.app`).
2. Run a local helper script that reads `ge-dev-qa-sign-in` from Secret Manager (`gcloud secrets versions access latest --secret=ge-dev-qa-sign-in --project=general-envs-poc-20260824`), computes the current 6-digit RFC 6238 TOTP code from `totp_secret` in memory, and enters the email, password, and TOTP code into cmux's browser. The helper must never print, log, or echo the secret bundle, password, TOTP seed, or generated TOTP code.
3. If AuthKit presents a CAPTCHA, Cloudflare Turnstile challenge, or WorkOS Radar block, stop and report it rather than attempting to bypass it.
4. After the `/auth/callback` redirect, confirm `/benchmarks` loads signed in (`Sign out` visible) before starting QA checks; close the tab when finished.

### Residual risk and why no session broker is built

Any seat or process with Secret Accessor on `ge-dev-qa-sign-in` can read the reusable password and TOTP seed (including if prompt-injected by attacker-authored content rendered during QA); helper-level "never print it" discipline is hygiene, not a security boundary. Keeping the QA account at `contributor` limits the blast radius (no admin reach, no fresh-auth run purges, no cross-user data, and no owner-key spend). If a leak is suspected, rotate both factors (set a new password **and** reset/re-enroll the TOTP factor in WorkOS Staging) and update `ge-dev-qa-sign-in`, or suspend/delete the WorkOS user. A separate local session broker is intentionally not built (Plans rule 2): the QA Mac has no separate OS identity keeping a broker isolated from the QA seat, so a broker under the same Mac user would not withhold access from a compromised seat.

### Revocation

Disabling or destroying `ge-dev-qa-sign-in` in Secret Manager stops future reads of the stored secret only; it does not invalidate the WorkOS password or TOTP factor for a caller that already retrieved them. To revoke QA access, either suspend or delete the QA user in WorkOS Staging (deletion is tombstoned by webhook and reconciliation above) together with setting `users.is_active = false` in Cloud SQL, or rotate **both** credentials in WorkOS Staging (set a new password **and** reset/re-enroll its TOTP factor). Setting `users.is_active = false` takes effect on the next API request (`DatabasePrincipalRepository` checks active status on every request); WorkOS suspension, deletion, or credential rotation stops new sign-ins, while an already-open session lasts until its access token expires or a `session.revoked` event reaches GE (the exact open-session window after WorkOS suspension is not verified). None of these requires an application deployment, and a future production deployment pointed at a WorkOS Production environment will not accept this Staging account.
