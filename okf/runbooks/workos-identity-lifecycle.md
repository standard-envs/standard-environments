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

This repository reads nothing from WorkOS. Since STA-1061 slice 1.15 it has no webhook
route, Events API client, identity sync, profile lookup, invitation client, reconcile
command or owner-mapping command, and since slice 1.17 no token check. A build that signs
people in, such as the production build, supplies them: its own API route,
`identity_startup` and `identity_recovery` on the control worker, a profile source for
account storage, and the provider that checks tokens. How each of them works, with its
operator commands and QA sign-in, is documented with that build since 2026-12-24 (STA-1062).

This repository keeps what every build shares: account storage with its tombstone and
revocation checks (`DatabasePrincipalRepository`), the identity locks
(`services/identity_lifecycle.py`), and the `identity_deletions` and
`session_revocations` tables. It writes to neither table. The `identity_event_cursors`,
`session_revocation_cursors`, `people_directory_rows`, `people_directory_state` and
`people_invitations` tables stay in the database with no Python class here.

## Deletion reconciliation

WorkOS deletes a user; a build that signs people in learns of it and stores one permanent
tombstone per provider and subject in `identity_deletions`. Nothing here writes that table.
Code that does so must, in the transaction that stores the tombstone:

- take each mapped account `FOR KEY SHARE`, then the subjects' identity locks, then the board
  key lock (`lock_board_keys`), and only then insert, the order a role change uses. The insert
  empties each account's stored list, whose trigger deletes the account's own key rows in that
  statement, rows a key write in flight under the lock may be about to delete;
- read the mapped accounts again after the insert, so an account a sign-in mapped to a
  deleted subject just before the lock is included;
- set `look_at` on the live plugin runs and Task QA chats those accounts submitted, own or pay
  for (`access_looks.mark_access_looks`), so each stops at its next look instead of the
  sweep's next pass;
- ask the board key rule again for each account's own Analyze boards and stored leaderboard
  pages (`store_account_board_keys`, 2026-11-30, STA-74), in one call for all of them.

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

Only an ordinary request runs first-login creation (`resolve`); a live
stream's re-check (`principal_for_identity`) reads the existing identity and refuses a
missing one without writing. It reads the identity and its account in one transaction
and leaves `users.email` and the profile-lookup claim as stored, so a changed email
reaches the account on the next ordinary sign-in or identity-sync pass.
Any tombstoned linked identity denies that GE account;
recovery/linking requires a separate reviewed procedure. GE's `is_active`, roles,
capabilities and mappings remain unchanged; its stored `users.permissions`
is emptied ("Stored permissions" below). The next reconcile shuts the account's workflows
and dates their removal, 30 days on
([ADR-0096](../adrs/adr-0096-deleted-data-is-removed-on-a-date.md)). An account closed before
`ACCOUNTS_SINCE` (`services/data_removals.py`) keeps its workflows and shares. Ordinary logout is
unrelated to deletion and does not change existing run authority.

Once no linked identity is tombstoned any more, the reviewed procedure gives the account its
workflows back. First its date goes, by itself, so that nothing below can keep it. The next
reconcile takes it away too, so this may find none:

```sql
DELETE FROM data_removals WHERE owner_id = '<user_id>' AND scope = 'account';
```

Then its workflows come back, except those its person had deleted. One whose name was used
again since gets the start of its ID behind the name:

```sql
WITH back AS (
    SELECT folder_id FROM trace_folders WHERE former_owner_id = '<user_id>'
    EXCEPT SELECT workflow_id FROM data_removals WHERE scope = 'workflow'
)
UPDATE trace_folders AS mine
SET owner_id = former_owner_id, former_owner_id = NULL,
    name = CASE WHEN EXISTS (
        SELECT FROM trace_folders AS other
        WHERE other.name = mine.name AND other.folder_id <> mine.folder_id
        AND (other.owner_id = '<user_id>' OR other.folder_id IN (SELECT folder_id FROM back))
    ) THEN mine.name || ' ' || left(mine.folder_id::text, 8) ELSE mine.name END
WHERE folder_id IN (SELECT folder_id FROM back)
RETURNING folder_id, name;
```

The workflows' shares, keys and database connections don't come back. To give back a workflow
its person had deleted, delete its own `data_removals` row as well. Otherwise the service
still removes its part on the old date, and the workflow gets no new date when it is deleted
again.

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
share before it restores the constraint. A changed
WorkOS email reaches `users.email` through verified signed email claims, with a user lookup
as fallback while the account has missing identity fields (writing `None` when unverified)
([profiles](../runbooks/workos-auth-foundation.md#profiles-and-names-2026-10-07)).

Migration `b38ca917f052` adds nullable `identities.profile_lookup_at` for an atomic five-minute recovery cooldown, including failed or empty WorkOS responses. Existing identities start eligible; downgrade removes only that timestamp. Apply the migration before running the updated API.

Migration 212 only advances the schema head after migration 456 and adds a partial
recent-run index for bounded task-result reads. It changes no WorkOS subject, user
mapping, session, deletion, role, or ownership behavior.

## Explicit owner mapping

An existing GE account is bound to a WorkOS subject only by a reviewed mapping, never by
email. The command that inserts one belongs to the build that signs people in. It changes no
data ownership, role or active state. Concurrent first login and mapping share the subject
lock.

## Fresh authentication and remaining gates

WorkOS puts `auth_time` in access tokens and updates it on active authentication, not on a
token refresh, so `iat` is not a substitute. Since 2026-12-04 (STA-100) the provider passes a
signed `auth_time` as `Principal.authenticated_at`, and `deps.require_fresh_auth`
(`FreshAdmin` / `FreshOwner`) enforces `GE_IDENTITY__ADMIN_FRESH_AUTH_SECONDS` (default
900 s, 15 minutes) on OIDC destructive admin actions. Here those are
`POST /admin/runs/purge` and `DELETE /forks/{fork_task_id}/return-runs`; a build's own
routes may take the same dependencies. Missing or stale `auth_time` and API
keys are refused with `403 {"detail": {"code": "reauthentication_required", ...}}`, which
sends the web client to `reauthHref` (`web/src/lib/auth-config.ts`), a page the build that
signs people in supplies. Urgent owner-authorized disable/cancel (`operator-cancel`) and
reads or previews stay ungated.

Recovery assurance, fresh authentication for credential/API-key actions, credential
revocation for running compute and full state reconciliation remain follow-up work.

## Review and proof

The tests of the feeds, mapping and webhook live with the build that has them. No
real-provider or production-lifecycle certification is implied here.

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

## Identity sync (STA-577)

The control worker takes a build's identity work as registrations (STA-1056):
`identity_startup`, one pass at worker start with failure-only backoff, and
`identity_recovery`, steps that `remote-lane-reconcile` runs right after `gateway_sync_asks`
to recover what a webhook never delivered. This repository registers neither since STA-1061
slice 1.15, so nothing runs in their place. The standalone `workos-identity` schedule row and
the `identity-sync` compose service are gone.

## Session revocation

`session_revocations` holds one row per provider and session ID, its primary key. A build
that signs people in stores them; an idempotent insert must preserve existing entries. A row
blocks only a token with the same signed session ID.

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
principal read holds. Code that stores tombstones therefore takes each mapped account
`FOR KEY SHARE` before its identity locks, and stores a batch in one statement, so the
batch's accounts lock in id order.
Downgrade drops the triggers, the functions and both columns.
Since 2026-11-29 the generation is published to Zero beside `display_scrub_generation` (the list is not), and an open tab mints a fresh sync token when its own generation rises ([Zero display sync](../architectures/zero-display-sync.md)).
